"""Regression tests for the ported broadcast engine.

The expected timelines were produced by the site's own engine (the exported
``fn()`` in the production bundle). Run from the repository root:

    python3 -m unittest discover -s tests
"""

from __future__ import annotations

import json
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "plugin.video.spelunkr", "resources", "lib"))

import schedule  # noqa: E402


def _load(name):
    with open(os.path.join(HERE, "data", name), encoding="utf-8") as handle:
        return json.load(handle)


class ReferenceTimelineTest(unittest.TestCase):
    def test_matches_site_engine(self):
        fixtures = _load("channels.json")
        expected = _load("expected.json")
        by_id = {}
        for entry in fixtures["channels"]:
            manifest = _load(entry["manifest"])
            platforms = {}
            if entry["platform"]:
                platforms[entry["platform"]] = _load(
                    os.path.basename(entry["platform"])
                )
            channel = {
                "id": entry["id"],
                "versions": [entry["pointer"]],
            }
            playlist = schedule.build_playlist(
                channel, {int(entry["pointer"]["v"]): manifest}, platforms
            )
            by_id[entry["id"]] = playlist

        self.assertEqual(len(expected), 9)
        for request in expected:
            playlist = by_id[request["channel"]]
            for row in request["rows"]:
                got = schedule.current(playlist, row["at"])
                self.assertIsNotNone(got)
                for key in (
                    "type",
                    "id",
                    "index",
                    "key",
                    "version",
                    "cycle",
                    "startMs",
                    "endMs",
                    "offset",
                    "count",
                ):
                    value = got["item"].get("id") if key == "id" else (
                        got["item"].get("type") if key == "type" else got.get(key)
                    )
                    self.assertEqual(
                        value,
                        row[key],
                        f"{request['channel']} at {row['at']} {key}",
                    )

    def test_break_and_ad_duration_are_whole_milliseconds(self):
        fixtures = _load("channels.json")
        for entry in fixtures["channels"]:
            manifest = _load(entry["manifest"])
            platforms = {}
            if entry["platform"]:
                platforms[entry["platform"]] = _load(
                    os.path.basename(entry["platform"])
                )
            playlist = schedule.build_playlist(
                {"id": entry["id"], "versions": [entry["pointer"]]},
                {int(entry["pointer"]["v"]): manifest},
                platforms,
            )
            now = entry["pointer"]["epochMs"] + 3600_000
            for item in schedule.walk(playlist, now, limit=40):
                self.assertIsInstance(item["endMs"] - item["startMs"], int)
                self.assertGreater(item["endMs"], item["startMs"])


if __name__ == "__main__":
    unittest.main()
