"""Spelunkr broadcast schedule.

The website does not stream a single URL per channel. It stores each channel as
an ordered manifest of Internet Archive videos plus a deterministic layer of
bump breaks and, on some channels, ad slices. Every channel has an ``epochMs``;
time is cut into cycles from that epoch, and the current programme is found by
rebuilding the cycle that contains "now". All of it is deterministic, so this
module is a faithful Python port of the engine in the site's JS bundle.

Nothing here imports Kodi. ``tools/reference_schedule.mjs`` runs the original
engine from the site bundle and the tests compare both implementations.
"""

from __future__ import annotations

import bisect
import datetime as _dt
import math
import re
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

UINT32 = 1 << 32
INT32_MAX = (1 << 31) - 1
INT32_MIN = -(1 << 31)

# Engine constants (same names as the site where practical).
OM = 5  # highest engine this port understands
QL = 1
EB = 2
TB = 5  # engine version that introduced the bump deck
AB = 8  # built-cycle cache size

ZL = 20 * 60 * 1000  # default ad gap: 20 minutes
OH = 336 * 60 * 60 * 1000  # 14 days
WT = 1_000_000
BI = 20_000
RM = 24 * 60 * 60 * 1000
UB = 60 * 60 * 1000
LB = (3, 6)

XL = 3_500
TI = 1_000
CO = 1_000
KM = 300
EM_SLIDE = 2_500
SLIDE_LEAD = 1_500
SLIDE_PER_CHAR = 55
FADE = 4_000


def _u32(value: int) -> int:
    return value & 0xFFFFFFFF


def _i32(value: int) -> int:
    value &= 0xFFFFFFFF
    return value - UINT32 if value >= 0x80000000 else value


def _imul(a: int, b: int) -> int:
    return _i32(_i32(a) * _i32(b))


def js_hash(text: str) -> int:
    """``lr()`` from the site: a 32-bit string hash over UTF-16 units."""
    value = 0
    raw = text.encode("utf-16-le", "surrogatepass")
    for i in range(0, len(raw), 2):
        unit = raw[i] | (raw[i + 1] << 8)
        value = _i32(_i32(value << 5) - value + unit)
    return value


class JsRandom:
    """The site's ``vs()``: a mulberry32-style PRNG seeded by a JS int32."""

    __slots__ = ("_state",)

    def __init__(self, seed: int) -> None:
        self._state = _i32(seed)

    def __call__(self) -> float:
        state = _i32(self._state + 1831565813)
        self._state = state
        n = _imul(state ^ (_u32(state) >> 15), 1 | state)
        n = _i32(n ^ _i32(n + _imul(n ^ (_u32(n) >> 7), 61 | n)))
        return _u32(n ^ (_u32(n) >> 14)) / UINT32


def utf16_len(text: str) -> int:
    return len(text.encode("utf-16-le", "surrogatepass")) // 2


def _int(value: Any) -> Optional[int]:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return None


def _js_parse_int(value: Any) -> Optional[int]:
    """parseInt() for the year strings in manifests."""
    if value is None or isinstance(value, bool):
        return None
    match = re.match(r"\s*([+-]?\d+)", str(value))
    return int(match.group(1)) if match else None


def slide_ms(text: str) -> int:
    return max(EM_SLIDE, SLIDE_LEAD + utf16_len(text or "") * SLIDE_PER_CHAR)


def slides_ms(slides: Iterable[Dict[str, Any]]) -> int:
    return sum(slide_ms(s.get("text", "")) for s in slides or [])


def bump_break_ms(channel_bump: Dict[str, Any], platform_bump: Dict[str, Any]) -> int:
    return (
        XL
        + slides_ms(channel_bump.get("slides") or [])
        + TI
        + CO
        + KM
        + slides_ms(platform_bump.get("slides") or [])
        + TI
        + CO
    )


# ---------------------------------------------------------------------------
# Bump selection


def _date_range_matches(date_range: Any, when_ms: int) -> bool:
    if not isinstance(date_range, (list, tuple)) or len(date_range) != 2:
        return False
    start, end = date_range
    if not isinstance(start, str) or not isinstance(end, str):
        return False
    when = _dt.datetime.fromtimestamp(when_ms / 1000.0, tz=_dt.timezone.utc)
    if re.match(r"^\d{4}-", start):
        try:
            lo = _dt.datetime.fromisoformat(start + "T00:00:00+00:00")
            hi = _dt.datetime.fromisoformat(end + "T23:59:59.999000+00:00")
        except ValueError:
            return False
        return lo <= when <= hi

    def month_day(text: str) -> int:
        try:
            month, day = text.split("-")[:2]
            return int(month) * 100 + int(day)
        except (ValueError, AttributeError):
            return -1

    today = (when.month) * 100 + when.day
    lo = month_day(start)
    hi = month_day(end)
    if lo < 0 or hi < 0:
        return False
    return lo <= today <= hi if lo <= hi else (today >= lo or today <= hi)


def _active_bumps(bumps: List[Dict[str, Any]], when_ms: int) -> List[Dict[str, Any]]:
    live = [b for b in bumps if b.get("active") is not False]
    seasonal = [b for b in live if b.get("date_range")]
    if any(_date_range_matches(b.get("date_range"), when_ms) for b in seasonal):
        return [
            b
            for b in live
            if not b.get("date_range") or _date_range_matches(b.get("date_range"), when_ms)
        ]
    return [b for b in live if not b.get("date_range")]


def pick_bump(
    bumps: Optional[List[Dict[str, Any]]],
    break_index: int,
    owner: str,
    seed: str,
    when_ms: int,
) -> Optional[Dict[str, Any]]:
    if not bumps:
        return None
    live = _active_bumps(bumps, when_ms)
    if not live:
        return None
    rng = JsRandom(js_hash(f"{owner}-break-{break_index}-{seed}"))
    return live[math.floor(rng() * len(live))]


def _shuffle_deck(
    bumps: List[Dict[str, Any]], recent: List[str], seed: str
) -> List[Dict[str, Any]]:
    rng = JsRandom(seed)
    deck = list(bumps)
    for i in range(len(deck) - 1, 0, -1):
        j = math.floor(rng() * (i + 1))
        deck[i], deck[j] = deck[j], deck[i]

    half = math.floor(len(deck) / 2)
    pinned: Dict[str, int] = {}
    for i in range(min(half, len(recent)), 0, -1):
        pinned[recent[-i]] = half + 1 - i
    if not pinned:
        return deck

    pos_of = {bump.get("id"): idx for idx, bump in enumerate(deck)}
    for i in range(1, min(half, len(recent)) + 1):
        bump_id = recent[-i]
        at = pos_of.get(bump_id, -1)
        if at < 0 or at >= pinned.get(bump_id, 0):
            continue
        candidates = [
            j
            for j in range(pinned.get(bump_id, 0), len(deck))
            if pinned.get(deck[j].get("id"), 0) <= at
        ]
        if not candidates:
            continue
        swap = candidates[math.floor(rng() * len(candidates))]
        deck[at], deck[swap] = deck[swap], deck[at]
        pos_of[deck[at].get("id")] = at
        pos_of[deck[swap].get("id")] = swap
    return deck


def _new_deck(carry: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    if not carry:
        return {"order": [], "pos": 0, "key": None, "recent": [], "rounds": 0}
    return {
        "order": carry.get("order") or [],
        "pos": carry.get("pos") or 0,
        "key": carry.get("key"),
        "recent": list(carry.get("recent") or []),
        "rounds": 0,
    }


def pick_deck_bump(
    deck: Dict[str, Any],
    bumps: Optional[List[Dict[str, Any]]],
    owner: str,
    seed: str,
    when_ms: int,
) -> Optional[Dict[str, Any]]:
    if not bumps:
        return None
    live = _active_bumps(bumps, when_ms)
    if not live:
        return None
    seasonal = [b for b in bumps if b.get("date_range")]
    key = "|".join(
        str(b.get("id")) for b in seasonal if _date_range_matches(b.get("date_range"), when_ms)
    )
    if deck.get("key") != key or deck["pos"] >= len(deck["order"]):
        deck["order"] = _shuffle_deck(
            live, deck["recent"], js_hash(f"{owner}-deck-{seed}-{deck['rounds']}")
        )
        deck["rounds"] += 1
        deck["pos"] = 0
        deck["key"] = key
    if not deck["order"]:
        return None
    bump = deck["order"][deck["pos"]]
    deck["pos"] += 1
    deck["recent"].append(bump.get("id"))
    if len(deck["recent"]) > len(deck["order"]):
        deck["recent"].pop(0)
    return bump


# ---------------------------------------------------------------------------
# Bump audio


def _clip_bump(bump: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    slides = bump.get("slides") or []
    index = -1
    for i, slide in enumerate(slides):
        clip = slide.get("clip")
        if isinstance(clip, str) and clip.startswith("https://archive.org/download/") and len(clip) > 30:
            index = i
            break
    if index < 0:
        return None
    motion = 1
    while index + motion < len(slides) and slides[index + motion].get("under") is True:
        motion += 1
    slide = slides[index]
    track = slide.get("track") if isinstance(slide.get("track"), str) else None
    return {
        "track": track or None,
        "trackAt": slide.get("trackAt") or 0,
    }


def _bump_audio_for_track(
    bump: Dict[str, Any], audio: Optional[List[Dict[str, Any]]]
) -> Optional[Dict[str, Any]]:
    clip = _clip_bump(bump)
    track = clip.get("track") if clip else None
    if not track or not audio:
        return None
    for i, entry in enumerate(audio):
        if entry.get("filename") == track:
            chosen = dict(entry)
            chosen["startOffset"] = clip.get("trackAt") or 0
            chosen["fallbacks"] = [audio[(i + n) % len(audio)] for n in range(1, min(4, len(audio)))]
            return chosen
    return None


def pick_bump_audio(
    audio: Optional[List[Dict[str, Any]]],
    bump_id: Optional[str],
    break_index: int,
    seed: str,
) -> Optional[Dict[str, Any]]:
    if not audio or not bump_id:
        return None
    rng = JsRandom(js_hash(f"{bump_id}-audio-{break_index}-{seed}"))
    index = math.floor(rng() * len(audio))
    chosen = dict(audio[index])
    chosen["startOffset"] = math.floor(rng() * 60)
    chosen["fallbacks"] = [audio[(index + n) % len(audio)] for n in range(1, min(4, len(audio)))]
    return chosen


def _bump_audio(
    bump: Dict[str, Any],
    audio: Optional[List[Dict[str, Any]]],
    break_index: int,
    seed: str,
) -> Optional[Dict[str, Any]]:
    return _bump_audio_for_track(bump, audio) or pick_bump_audio(
        audio, bump.get("id"), break_index, seed
    )


def pick_block_sting(
    stings: Optional[List[Dict[str, Any]]],
    break_index: int,
    owner: str,
    seed: str,
) -> Optional[Dict[str, Any]]:
    if not stings:
        return None
    rng = JsRandom(js_hash(f"{owner}-card-{break_index}-{seed}"))
    return stings[math.floor(rng() * len(stings))]


# ---------------------------------------------------------------------------
# Ad planner


def _year(item: Dict[str, Any]) -> Optional[int]:
    return _js_parse_int(item.get("year"))


def _ad_phase(slice_: Dict[str, Any]) -> int:
    return math.floor(JsRandom(js_hash(f"ad-{slice_.get('id')}"))() * WT)


def _ad_phases(slices: List[Dict[str, Any]]) -> List[int]:
    phases = [_ad_phase(s) for s in slices]
    result = [0] * len(slices)
    order = sorted(
        range(len(slices)),
        key=lambda i: (phases[i], slices[i].get("id") or "", i),
    )
    for place, i in enumerate(order):
        result[i] = math.floor((place * WT) / len(slices))
    return result


def _ad_start(ads: Dict[str, Any], channel_id: str) -> int:
    start = _int(ads.get("start"))
    if start is None or start < 0 or start >= 1000:
        start = _u32(js_hash(f"ads-{channel_id}")) % 1000
    return start * (WT // 1000)


def _ad_supply(
    items: List[Dict[str, Any]],
    block: Optional[Dict[str, Any]],
    gap_ms: int,
    slice_ms: float,
) -> Dict[str, Any]:
    cycle_ms = 0
    since = 0
    block_run = 0
    total = 0
    by_year: Dict[Optional[int], int] = {}
    for i, item in enumerate(items):
        duration = int(item.get("duration") or 0) * 1000
        cycle_ms += duration
        since += duration
        block_run += duration
        if block and i < len(items) - 1 and block_run < int(block.get("lengthMs") or 0):
            card = int(block.get("cardMs") or 0)
            cycle_ms += card
            since += card
            block_run += card
            continue
        block_run = 0
        nxt = items[(i + 1) % len(items)]
        if item.get("offAir") is not True and nxt.get("offAir") is not True and since >= gap_ms:
            total += 1
            key = _year(item)
            by_year[key] = by_year.get(key, 0) + 1
            cycle_ms += BI + slice_ms
            since = BI / 2
        else:
            cycle_ms += BI
            since += BI
    return {"cycleMs": cycle_ms, "total": total, "byYear": by_year}


class AdPlan:
    def __init__(
        self,
        slices: List[Dict[str, Any]],
        items: List[Dict[str, Any]],
        block: Optional[Dict[str, Any]],
        gap_ms: int,
        channel_id: str,
        decades: Optional[int],
    ) -> None:
        self.slices = slices
        self.decades = decades
        self.phases = _ad_phases(slices)
        avg = sum(int(s.get("lengthMs") or 0) for s in slices) / len(slices) if slices else 0
        self.rates = _ad_supply(items, block, gap_ms, avg)
        self.years = [_year(s) for s in slices]
        self.start = _ad_start({"start": None}, channel_id)
        self._cache: Dict[Any, Any] = {}

    def _tier(self, anchor: Optional[int], tolerance: Any) -> Dict[str, Any]:
        # ``tolerance`` may be a number, the string "dN", or infinity.
        key = (anchor, tolerance)
        if key in self._cache:
            return self._cache[key]
        limit = None
        if isinstance(tolerance, str) and tolerance.startswith("d"):
            limit = int(tolerance[1:])

        def matches(year: Optional[int]) -> bool:
            if tolerance == math.inf:
                return True
            if year is None or anchor is None:
                return False
            if limit is not None:
                return abs(math.floor(year / 10) - math.floor(anchor / 10)) <= limit
            return abs(year - anchor) <= tolerance

        chosen = [
            i
            for i, slice_ in enumerate(self.slices)
            if slice_.get("anywhere") is True or matches(self.years[i])
        ]
        chosen.sort(key=lambda i: (self.phases[i], self.slices[i].get("id") or "", i))
        occurrences = sum(n for year, n in self.rates["byYear"].items() if matches(year))
        cycle_ms = self.rates["cycleMs"]
        months = (occurrences * OH) / cycle_ms if cycle_ms > 0 else 0
        healthy = len(chosen) > 0 and len(chosen) >= months
        round_ms = (
            OH
            if healthy or not chosen
            else max(UB, math.floor((len(chosen) * cycle_ms) / occurrences))
        )
        tier = {
            "tol": tolerance,
            "list": chosen,
            "places": [self.phases[i] for i in chosen],
            "roundMs": round_ms,
            "healthy": healthy,
        }
        self._cache[key] = tier
        return tier

    def tiers(self, anchor: Optional[int]) -> List[Dict[str, Any]]:
        if anchor is None:
            values: List[Any] = [math.inf]
        else:
            values = [*LB, *([f"d{self.decades}"] if getattr(self, "decades", None) else []), math.inf]
        tiers = [self._tier(anchor, value) for value in values]
        start = 0
        for i, tier in enumerate(tiers):
            if tier["healthy"] or tier["tol"] == math.inf:
                start = i
                break
        return tiers[start:]


def make_ad_plan(
    ads: Dict[str, Any],
    items: List[Dict[str, Any]],
    block: Optional[Dict[str, Any]],
    gap_ms: int,
    channel_id: str,
) -> AdPlan:
    slices = ads.get("slices") or []
    decades = ads.get("decades")
    if not (_int(decades) and _int(decades) >= 1):
        decades = None
    plan = AdPlan(slices, items, block, gap_ms, channel_id, decades)
    plan.start = _ad_start(ads, channel_id)
    return plan


def _phase_at(time_ms: int, round_ms: int, start: int) -> int:
    return (math.floor(((time_ms % round_ms) * WT) / round_ms) + start) % WT


def pick_ad(
    plan: AdPlan,
    recent: Set[int],
    anchor: Optional[int],
    now_ms: int,
    since_ms: Optional[int] = None,
) -> int:
    if since_ms is None:
        since_ms = now_ms
    if len(recent) >= len(plan.phases):
        recent.clear()
    tiers = [t for t in plan.tiers(anchor) if t["list"]]
    starts: List[int] = []
    for tier in tiers:
        count = len(tier["list"])
        at_now = _phase_at(since_ms, tier["roundMs"], plan.start)
        at_prev = _phase_at(now_ms, tier["roundMs"], plan.start)
        window = 0 if now_ms <= since_ms else (
            WT if now_ms - since_ms >= tier["roundMs"] else (at_prev - at_now + WT) % WT
        )
        back_window = math.floor((min(RM, tier["roundMs"]) * WT) / tier["roundMs"])
        first = bisect.bisect_left(tier["places"], at_now + 1)
        starts.append(first)
        for step in range(count):
            i = (first + step) % count
            if ((tier["places"][i] - at_now + WT) % WT or WT) > window:
                break
            if tier["list"][i] not in recent:
                recent.add(tier["list"][i])
                return tier["list"][i]
        for step in range(1, count + 1):
            i = (first - step + count * 2) % count
            if (at_now - tier["places"][i] + WT) % WT >= back_window:
                break
            if tier["list"][i] not in recent:
                recent.add(tier["list"][i])
                return tier["list"][i]
    for tier, first in zip(tiers, starts):
        count = len(tier["list"])
        for step in range(1, count + 1):
            i = (first - step + count * 2) % count
            if tier["list"][i] not in recent:
                recent.add(tier["list"][i])
                return tier["list"][i]
    return -1


# ---------------------------------------------------------------------------
# Cycle builder


def build_cycle(
    version: "Version", cycle: int, opts: Optional[Dict[str, Any]] = None
) -> List[Dict[str, Any]]:
    opts = opts or {}
    items: List[Dict[str, Any]] = version.items
    first_index = version.start_index if cycle == 0 else 0
    sequence = items[first_index:]
    bumps = version.bumps
    if not bumps:
        return [{**item, "type": "video"} for item in sequence]

    block = version.block
    ads = version.ads
    has_ads = bool(ads and ads.get("slices") and cycle >= 0)
    use_deck = version.engine >= TB and cycle >= 0
    ad_out: Optional[Dict[str, Any]] = {} if has_ads else None
    deck_out: Optional[Dict[str, Any]] = {} if use_deck else None
    ad_carry = (
        version.ad_carry[cycle]
        if has_ads and cycle >= 1 and cycle < len(version.ad_carry)
        else None
    )
    deck_carry = (
        version.deck_carry[cycle]
        if use_deck and cycle >= 1 and cycle < len(version.deck_carry)
        else None
    )

    ad_plan = None
    gap_ms = ZL
    if has_ads:
        gap = ads.get("gapMs")
        if _int(gap) is not None:
            gap_ms = int(gap)
        ad_plan = version.ad_plan()

    deck = _new_deck(deck_carry)
    channel_bumps = bumps.get("channelBumps") or []
    platform_bumps = bumps.get("platformBumps") or []
    channel_audio = bumps.get("channelAudio") or []
    platform_audio = bumps.get("platformAudio") or []
    seed = f"{version.v}.{cycle}"

    result: List[Dict[str, Any]] = []
    clock = int(opts.get("cycleStartMs") or 0)
    block_run = 0
    since_ad = 0
    ads_this_cycle: List[List[int]] = []
    recent_ads: Set[int] = {
        pair[0]
        for pair in (ad_carry or {}).get("recent", [])
        if isinstance(pair, (list, tuple))
        and _int(pair[0]) is not None
        and 0 <= int(pair[0]) < len((ads or {}).get("slices") or [])
    }
    from_ms = _int((ad_carry or {}).get("fromMs"))
    up_next_index = 0
    season_at = opts.get("seasonAtMs")

    for offset, item in enumerate(sequence):
        break_index = first_index + offset
        result.append({**item, "type": "video"})
        duration = int(item.get("duration") or 0) * 1000
        clock += duration
        block_run += duration
        since_ad += duration

        if block and offset < len(sequence) - 1 and block_run < int(block.get("lengthMs") or 0):
            sting = pick_block_sting(block.get("stings"), break_index, version.channel_id, seed)
            length = int(sting.get("lengthMs") or 0) if sting else int(block.get("cardMs") or 0)
            result.append(
                {
                    "type": "up-next",
                    "breakIndex": break_index,
                    "cardIndex": up_next_index,
                    "sting": sting,
                    "duration": length / 1000,
                    "durationMs": length,
                }
            )
            up_next_index += 1
            clock += length
            block_run += length
            since_ad += length
            continue

        block_run = 0
        when = season_at if season_at is not None else clock
        channel_bump = (
            pick_deck_bump(deck, channel_bumps, version.channel_id, seed, when)
            if use_deck
            else pick_bump(channel_bumps, break_index, version.channel_id, seed, when)
        )
        platform_bump = pick_bump(platform_bumps, break_index, "spelunkr", seed, when)
        if not (channel_bump and platform_bump):
            continue

        channel_audio_choice = _bump_audio(
            channel_bump, channel_audio, break_index, seed
        )
        platform_audio_choice = _bump_audio(
            platform_bump, platform_audio, break_index, seed
        )
        next_item = sequence[offset + 1] if offset < len(sequence) - 1 else version.wrap_item

        if (
            has_ads
            and item.get("offAir") is not True
            and (next_item is None or next_item.get("offAir") is not True)
            and since_ad >= gap_ms
        ):
            assert ad_plan is not None and ads is not None
            slice_index = pick_ad(
                ad_plan,
                recent_ads,
                _year(item),
                clock,
                from_ms if from_ms is not None else clock - since_ad,
            )
            from_ms = None
            ads_this_cycle.append([slice_index, clock])
            slices = ads.get("slices") or []
            if slice_index < 0 or slice_index >= len(slices):
                slice_index = 0
            ad_slice = slices[slice_index]
            open_ms = XL + slides_ms(channel_bump.get("slides") or []) + TI + CO
            close_ms = slides_ms(platform_bump.get("slides") or []) + TI + CO
            result.append(
                {
                    "type": "bump-break",
                    "half": "open",
                    "breakIndex": break_index,
                    "channelBump": channel_bump,
                    "channelAudio": channel_audio_choice,
                    "duration": open_ms / 1000,
                    "durationMs": open_ms,
                }
            )
            result.append(
                {
                    "type": "ad",
                    "breakIndex": break_index,
                    "slice": ad_slice,
                    "sliceIndex": slice_index,
                    "duration": int(ad_slice.get("lengthMs") or 0) / 1000,
                    "durationMs": int(ad_slice.get("lengthMs") or 0),
                }
            )
            result.append(
                {
                    "type": "bump-break",
                    "half": "close",
                    "breakIndex": break_index,
                    "platformBump": platform_bump,
                    "platformAudio": platform_audio_choice,
                    "duration": close_ms / 1000,
                    "durationMs": close_ms,
                }
            )
            clock += open_ms + int(ad_slice.get("lengthMs") or 0) + close_ms
            since_ad = close_ms
            if ad_out is not None:
                ad_out["fromMs"] = clock
            continue

        length = bump_break_ms(channel_bump, platform_bump)
        result.append(
            {
                "type": "bump-break",
                "breakIndex": break_index,
                "channelBump": channel_bump,
                "platformBump": platform_bump,
                "channelAudio": channel_audio_choice,
                "platformAudio": platform_audio_choice,
                "duration": length / 1000,
                "durationMs": length,
            }
        )
        clock += length
        since_ad += length

    if has_ads and ad_out is not None:
        if not ads_this_cycle:
            ad_out["fromMs"] = from_ms if from_ms is not None else int(opts.get("cycleStartMs") or 0)
        ad_out["recent"] = [
            pair
            for pair in [*((ad_carry or {}).get("recent") or []), *ads_this_cycle]
            if pair[1] >= clock - RM
        ]
        _set_index(version.ad_carry, cycle + 1, ad_out)
    if use_deck and deck_out is not None:
        deck_out.update(
            {
                "order": deck["order"],
                "pos": deck["pos"],
                "key": deck["key"],
                "recent": deck["recent"],
            }
        )
        _set_index(version.deck_carry, cycle + 1, deck_out)
    return result


def _set_index(values: List[Any], index: int, value: Any) -> None:
    while len(values) <= index:
        values.append(None)
    values[index] = value


def cycle_length(entries: List[Dict[str, Any]]) -> int:
    return sum(
        int(entry.get("durationMs"))
        if entry.get("durationMs") is not None
        else int(entry.get("duration") or 0) * 1000
        for entry in entries
    )


class Version:
    def __init__(
        self,
        channel_id: str,
        manifest: Dict[str, Any],
        platform: Optional[Dict[str, Any]],
        pointer: Dict[str, Any],
    ) -> None:
        self.channel_id = channel_id
        self.items: List[Dict[str, Any]] = manifest.get("items") or []
        self.engine = int(manifest.get("engine") or 0)
        self.v = int(pointer.get("v") or manifest.get("version") or 0)
        self.epoch_ms = int(pointer.get("epochMs") or manifest.get("epochMs") or 0)
        effective = pointer.get("effectiveAtMs")
        self.effective_at_ms = int(effective if effective is not None else self.epoch_ms)
        self.start_index = int(pointer.get("startIndex") or 0)
        self.wrap_item = self.items[0] if self.items else None
        self.block = manifest.get("block")
        self.ads = manifest.get("ads") if (manifest.get("ads") or {}).get("slices") else None
        channel_bumps = manifest.get("bumps") or []
        platform_bumps = (platform or {}).get("bumps") or []
        if channel_bumps and platform_bumps:
            if manifest.get("audioOverlay"):
                pools = manifest.get("audioPools") or {}
                channel_audio = [track for pool in pools.values() for track in pool]
            else:
                channel_audio = manifest.get("audio") or []
            self.bumps = {
                "channelBumps": channel_bumps,
                "platformBumps": platform_bumps,
                "channelAudio": channel_audio,
                "platformAudio": (platform or {}).get("audio") or [],
            }
        else:
            self.bumps = None
        self.fwd: List[Dict[str, int]] = []
        self.back: List[Dict[str, int]] = []
        self.built: Dict[int, Dict[str, Any]] = {}
        self.cycle_entries: Dict[int, List[Dict[str, Any]]] = {}
        self.ad_carry: List[Any] = []
        self.deck_carry: List[Any] = []
        self._ad_plan: Optional[AdPlan] = None

    def ad_plan(self) -> Optional[AdPlan]:
        if self._ad_plan is not None or not self.ads:
            return self._ad_plan
        gap = self.ads.get("gapMs")
        gap_ms = int(gap) if _int(gap) is not None else ZL
        self._ad_plan = make_ad_plan(
            self.ads, self.items, self.block, gap_ms, self.channel_id
        )
        return self._ad_plan


class Playlist:
    def __init__(self, channel_id: str, versions: List[Version]) -> None:
        self.channel_id = channel_id
        self.versions = sorted(versions, key=lambda v: v.v)

    def version_at(self, when_ms: int) -> Optional[Version]:
        chosen = None
        for version in self.versions:
            if version.effective_at_ms <= when_ms:
                chosen = version
        if chosen is None and self.versions:
            first = min(
                self.versions,
                key=lambda v: (v.effective_at_ms, -v.v),
            )
            return first
        return chosen

    def next_effective(self, version: Version, when_ms: int) -> Optional[int]:
        candidates = [
            v.effective_at_ms
            for v in self.versions
            if v.v > version.v and v.effective_at_ms > when_ms
        ]
        return min(candidates) if candidates else None


def _cycle(version: Version, index: int) -> Dict[str, int]:
    if index >= 0:
        while len(version.fwd) <= index:
            start = (
                version.fwd[-1]["startMs"] + version.fwd[-1]["lengthMs"]
                if version.fwd
                else version.epoch_ms
            )
            entries = build_cycle(version, len(version.fwd), {"cycleStartMs": start})
            version.cycle_entries[len(version.fwd)] = entries
            version.fwd.append({"startMs": start, "lengthMs": cycle_length(entries)})
        return version.fwd[index]

    reverse = -index - 1
    while len(version.back) <= reverse:
        start = version.back[-1]["startMs"] if version.back else version.epoch_ms
        entries = build_cycle(
            version, -(len(version.back) + 1), {"seasonAtMs": version.epoch_ms}
        )
        version.cycle_entries[-(len(version.back) + 1)] = entries
        length = cycle_length(entries)
        version.back.append({"startMs": start - length, "lengthMs": length})
    return version.back[reverse]


def _cycle_index(version: Version, when_ms: int) -> int:
    if when_ms >= version.epoch_ms:
        last = version.fwd[-1] if version.fwd else None
        if last and when_ms < last["startMs"] + last["lengthMs"]:
            # Binary search the already-built cycles.
            lo, hi = 0, len(version.fwd) - 1
            while lo < hi:
                mid = (lo + hi + 1) // 2
                if version.fwd[mid]["startMs"] <= when_ms:
                    lo = mid
                else:
                    hi = mid - 1
            return lo
        index = len(version.fwd) - 1 if version.fwd else 0
        while True:
            cycle = _cycle(version, index)
            if when_ms < cycle["startMs"] + cycle["lengthMs"]:
                return index
            index += 1

    index = -1
    while _cycle(version, index)["startMs"] > when_ms:
        index -= 1
    return index


def _entries(version: Version, cycle: int) -> Dict[str, Any]:
    if cycle in version.built:
        return version.built[cycle]
    span = _cycle(version, cycle)  # ensure carries are built in order
    seq = version.cycle_entries.get(cycle)
    if seq is None:
        seq = build_cycle(
            version,
            cycle,
            {"cycleStartMs": span["startMs"]}
            if cycle >= 0
            else {"seasonAtMs": version.epoch_ms},
        )
        version.cycle_entries[cycle] = seq
    video_index = version.start_index if cycle == 0 else 0
    offset = 0
    entries: List[Dict[str, Any]] = []
    for position, entry in enumerate(seq):
        length = (
            int(entry["durationMs"])
            if entry.get("durationMs") is not None
            else int(entry.get("duration") or 0) * 1000
        )
        built = {
            **entry,
            "index": position,
            "v": version.v,
            "key": f"{version.v}:{cycle}:{position}",
            "offMs": offset,
            "durMs": length,
            "startOffset": offset / 1000,
        }
        if entry.get("type") == "video":
            built["videoIndex"] = video_index
            video_index += 1
        entries.append(built)
        offset += length
    result = {
        "k": cycle,
        "startMs": span["startMs"],
        "lengthMs": span["lengthMs"],
        "seed": f"{version.v}.{cycle}",
        "entries": entries,
    }
    if len(version.built) > AB:
        version.built.pop(next(iter(version.built)))
    version.built[cycle] = result
    return result


def current(playlist: Playlist, when_ms: int) -> Optional[Dict[str, Any]]:
    """Return the programme on air at ``when_ms``.

    Mirrors ``fn()`` in the site: the result has ``item`` (type/title/etc.),
    ``offset`` (seconds into that entry), ``startMs``/``endMs`` (wall clock),
    and the version/cycle identifiers.
    """
    version = playlist.version_at(when_ms)
    if not version:
        return None
    cycle_index = _cycle_index(version, when_ms)
    built = _entries(version, cycle_index)
    entries = built["entries"]
    elapsed = when_ms - built["startMs"]
    offsets = [entry["offMs"] for entry in entries]
    index = bisect.bisect_right(offsets, elapsed) - 1
    index = max(0, min(index, len(entries) - 1))
    entry = entries[index]
    start = built["startMs"] + entry["offMs"]
    end = start + entry["durMs"]
    next_version = playlist.next_effective(version, when_ms)
    if next_version is not None and next_version < end:
        end = next_version
    return {
        "item": entry,
        "index": index,
        "key": entry["key"],
        "offset": math.floor((when_ms - start) / 1000),
        "offsetExact": (when_ms - start) / 1000,
        "remaining": (end - when_ms) / 1000,
        "startMs": start,
        "endMs": end,
        "version": version.v,
        "cycle": built["k"],
        "seed": built["seed"],
        "elapsed": elapsed / 1000,
        "cycleLength": built["lengthMs"] / 1000,
        "cycleProgress": elapsed / built["lengthMs"],
        "count": len(entries),
    }


def walk(playlist: Playlist, start_ms: int, limit: int = 12) -> List[Dict[str, Any]]:
    """Entries from ``start_ms`` forward, one per transition."""
    out: List[Dict[str, Any]] = []
    when = start_ms
    seen = set()
    for _ in range(limit):
        entry = current(playlist, when)
        if not entry:
            break
        marker = (entry["key"], entry["startMs"])
        if marker in seen:
            break
        seen.add(marker)
        out.append(entry)
        when = entry["endMs"]
    return out


def build_playlist(
    channel: Dict[str, Any],
    manifests: Dict[int, Dict[str, Any]],
    platforms: Dict[str, Dict[str, Any]],
) -> Playlist:
    """Build a playlist from a lineup channel and its fetched manifests.

    ``manifests`` is keyed by version number; missing entries are skipped.
    ``platforms`` is keyed by platform path.
    """
    versions: List[Version] = []
    for pointer in channel.get("versions") or []:
        v = int(pointer.get("v"))
        manifest = manifests.get(v)
        if not manifest:
            continue
        platform_path = manifest.get("platform")
        platform = platforms.get(platform_path) if platform_path else None
        versions.append(Version(channel["id"], manifest, platform, pointer))
    return Playlist(channel["id"], versions)
