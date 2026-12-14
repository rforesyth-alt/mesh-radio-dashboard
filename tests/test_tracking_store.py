# SPDX-License-Identifier: GPL-3.0-only
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from unittest.mock import patch
import unittest

import support  # noqa: F401
from dashboard_store import DashboardStore


TRACKER = "meshtastic:!0123abcd"
OTHER = "meshcore:" + "ab" * 32
RADIO = "meshtastic:usb:COM11"
SECOND = "meshtastic:usb:COM12"
NOW = 1_797_250_000


def position(report_id="report-1", timestamp=NOW, received_at=NOW, **fields):
    return {
        "report_id": report_id, "timestamp": timestamp, "received_at": received_at,
        "lat": 29.4, "lon": -98.5, "source": "meshtastic_position", **fields,
    }


class TrackingStoreTest(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(TemporaryDirectory())
        self.store = DashboardStore(Path(folder) / "tracking.sqlite3")
        self.enterContext(patch("dashboard_store.time.time", return_value=NOW))

    def tracker(self, hours=24):
        trackers = self.store.tracking_snapshot(hours)["trackers"]
        return next(tracker for tracker in trackers if tracker["id"] == TRACKER)

    def test_opening_database_with_no_tracking_tables_preserves_existing_state(self):
        with closing(sqlite3.connect(self.store.path)) as db, db:
            db.execute("DROP TABLE tracking_positions")
            db.execute("DROP TABLE watched_trackers")
        revision = self.store.set_profile(RADIO, "Earlier radio")
        self.store = DashboardStore(self.store.path)
        self.assertEqual(self.store.snapshot()["profiles"], {RADIO: "Earlier radio"})
        self.assertEqual(self.store.snapshot(revision), {"revision": revision, "unchanged": True})
        self.assertEqual(self.store.tracking_snapshot(), {"trackers": []})

    def test_watch_list_is_local_and_survives_restart(self):
        self.assertFalse(self.store.record_tracker_position(TRACKER, position(), RADIO))
        self.assertEqual(self.store.tracking_snapshot(), {"trackers": []})
        self.store.save_tracker(TRACKER, "Trail bag")
        self.assertTrue(self.store.is_tracking(TRACKER))
        self.store = DashboardStore(self.store.path)
        self.assertEqual(self.tracker(), {
            "id": TRACKER, "protocol": "meshtastic", "node_id": "!0123abcd", "label": "Trail bag",
            "stale_minutes": 15, "retention_days": 7, "latest": None, "history": [], "last_heard": None,
        })
        self.assertNotIn("Trail bag", str(self.store.snapshot()))

    def test_duplicate_reports_are_merged_without_moving_position_time(self):
        self.store.save_tracker(TRACKER, "Tracker")
        self.assertTrue(self.store.record_tracker_position(TRACKER, position(accuracy_m=730), RADIO))
        with ThreadPoolExecutor(2) as pool:
            futures = [pool.submit(self.store.record_tracker_position, TRACKER,
                                   position(timestamp=NOW + 3, received_at=NOW + 3), radio)
                       for radio in (SECOND, RADIO)]
            for future in futures:
                future.result()
        row = self.tracker()
        point, = row["history"]
        self.assertEqual(row["latest"], point)
        self.assertEqual(point["receivers"], [RADIO, SECOND])
        self.assertEqual(point["timestamp"], NOW)
        self.assertEqual(point["received_at"], NOW)
        self.assertEqual(point["accuracy_m"], 730)
        self.assertEqual(row["last_heard"], NOW + 3)

    def test_late_report_keeps_latest_pin_and_heard_is_independent(self):
        self.store.save_tracker(TRACKER, "Tracker")
        self.store.record_tracker_position(TRACKER, position(), RADIO)
        self.store.record_tracker_position(TRACKER, position("earlier", NOW - 60, NOW + 1), SECOND)
        self.store.record_tracker_heard(TRACKER, NOW + 120)
        self.store.record_tracker_heard(TRACKER, NOW + 100)
        row = self.tracker()
        self.assertEqual([p["timestamp"] for p in row["history"]], [NOW - 60, NOW])
        self.assertEqual(row["latest"]["timestamp"], NOW)
        self.assertEqual(row["last_heard"], NOW + 120)

    def test_tracker_battery_stays_separate_from_location_and_newer_activity(self):
        self.store.save_tracker(TRACKER, "Tracker")
        self.store.record_tracker_heard(TRACKER, NOW + 120)
        self.store.record_tracker_heard(TRACKER, NOW + 90, battery_percent=0)
        self.store.record_tracker_heard(TRACKER, NOW + 80, battery_percent=100)
        self.store.record_tracker_heard(TRACKER, NOW + 100, battery_percent=101)
        self.store.record_tracker_heard(TRACKER, NOW + 102, battery_percent=True)
        self.store.record_tracker_heard(TRACKER, NOW + 104, battery_percent=78.5)
        self.store = DashboardStore(self.store.path)
        row = self.tracker()
        self.assertEqual((row["battery_percent"], row["battery_at"]), (0, NOW + 90))
        self.assertEqual(row["last_heard"], NOW + 120)
        self.assertIsNone(row["latest"])
        self.store.record_tracker_heard(TRACKER, NOW + 130, battery_percent=100)
        row = self.tracker()
        self.assertEqual((row["battery_percent"], row["battery_at"]), (100, NOW + 130))

    def test_tracker_schema_created_without_battery_adds_optional_fields(self):
        self.store.save_tracker(TRACKER, "Tracker")
        with closing(sqlite3.connect(self.store.path)) as db, db:
            db.execute("ALTER TABLE watched_trackers DROP COLUMN battery_percent")
            db.execute("ALTER TABLE watched_trackers DROP COLUMN battery_at")
        self.store = DashboardStore(self.store.path)
        self.store.record_tracker_heard(TRACKER, NOW, battery_percent=42)
        self.assertEqual(self.tracker()["battery_percent"], 42)

    def test_seed_does_not_make_a_live_point_or_replace_one(self):
        self.store.save_tracker(TRACKER, "Tracker")
        self.store.record_tracker_position(TRACKER, position("seed", source="cached"), RADIO)
        row = self.tracker()
        self.assertEqual(row["latest"]["source"], "cached")
        self.assertEqual(row["history"], [])
        self.assertIsNone(row["last_heard"])
        self.store.record_tracker_position(TRACKER, position(received_at=NOW + 1), RADIO)
        self.store.record_tracker_position(TRACKER, position("seed-2", NOW + 2, NOW + 2, source="cached"), SECOND)
        self.assertEqual(self.tracker()["latest"]["report_id"], "report-1")

    def test_retention_expiry_clear_and_remove(self):
        self.store.save_tracker(TRACKER, "Tracker", retention_days=1)
        self.store.record_tracker_position(TRACKER, position("old", NOW - 86402, NOW - 86402), RADIO)
        self.store.record_tracker_position(TRACKER, position("old-latest", NOW - 86401, NOW - 86401), RADIO)
        row = self.tracker(168)
        self.assertEqual(row["history"], [])
        self.assertEqual(row["latest"]["report_id"], "old-latest")
        self.store.save_tracker(TRACKER, "New label", stale_minutes=20, retention_days=2)
        self.assertEqual([p["report_id"] for p in self.tracker(168)["history"]], ["old-latest"])
        self.store.clear_tracker_history(TRACKER)
        self.assertIsNone(self.tracker()["latest"])
        self.assertEqual(self.tracker()["label"], "New label")
        self.store.remove_tracker(TRACKER)
        self.assertFalse(self.store.record_tracker_heard(TRACKER, NOW))
        self.assertFalse(self.store.record_tracker_position(TRACKER, position(), RADIO))
        self.assertEqual(self.store.tracking_snapshot(), {"trackers": []})

    def test_invalid_settings_and_points_do_not_enter_the_journal(self):
        with self.assertRaises(ValueError):
            self.store.save_tracker("meshcore:1234", "Wrong device")
        with self.assertRaises(ValueError):
            self.store.save_tracker(OTHER, "Bad range", retention_days=0)
        self.store.save_tracker(TRACKER, "Tracker")
        for fields in ({"lat": float("nan")}, {"lon": -181}, {"lat": True}, {"source": "arbitrary"}):
            with self.subTest(fields=fields):
                with self.assertRaises(ValueError):
                    self.store.record_tracker_position(TRACKER, position(**fields), RADIO)
        self.assertIsNone(self.tracker()["latest"])
