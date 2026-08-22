"""Offline tests for the inventory store. Run from this directory's parent:
    python3 -m unittest tests.test_db   (or: python3 -m unittest discover -s tests)
"""
import os
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))
from db import DB, device_key  # noqa: E402

EV = {"time": "2024-01-02 03:04:05", "model": "Acurite-Tower", "id": 9001, "channel": "A",
      "battery_ok": 1, "temperature_C": 4.0, "humidity": 39, "mic": "CHECKSUM",
      "rssi": -0.4, "snr": 4.9, "noise": -5.3, "protocol": 40}


class TestDB(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = DB(os.path.join(self.tmp.name, "t.db"), packets_max=50, packets_days=7)

    def tearDown(self):
        self.tmp.cleanup()

    def test_key(self):
        self.assertEqual(device_key(EV), "Acurite-Tower|9001|A")
        self.assertIsNone(device_key({"time": "x"}))

    def test_record_and_rollups(self):
        now = time.time()
        self.db.record(EV, 433920000, now - 100)
        self.db.record(dict(EV, temperature_C=4.2, rssi=-1.0), 433920000, now)
        d = self.db.device("Acurite-Tower|9001|A")
        self.assertEqual(d["packets"], 2)
        self.assertAlmostEqual(d["rssi_avg"], -0.7, places=3)
        self.assertEqual(d["rssi_min"], -1.0)
        self.assertEqual(sorted(d["fields"]), ["battery_ok", "humidity", "temperature_C"])
        self.assertEqual(d["last_payload"]["temperature_C"], 4.2)
        self.assertEqual(d["bands"][0]["packets"], 2)
        c = self.db.counts(now)
        self.assertEqual((c["devices_24h"], c["new_24h"], c["packets_24h"]), (1, 1, 2))

    def test_since_and_sort(self):
        now = time.time()
        self.db.record(EV, 433920000, now - 3 * 86400)
        self.db.record(dict(EV, id=9002), 433920000, now)
        self.assertEqual(len(self.db.devices(since=now - 86400)), 1)
        self.assertEqual(len(self.db.devices()), 2)
        self.assertEqual(self.db.devices(sort="packets")[0]["packets"], 1)

    def test_cap(self):
        now = time.time()
        for i in range(80):
            self.db.record(dict(EV, id=i % 3), 433920000, now - 80 + i)
        self.db.prune(now)
        n = self.db.conn.execute("SELECT COUNT(*) FROM packets").fetchone()[0]
        self.assertEqual(n, 50)

    def test_scan_attribution(self):
        now = time.time()
        self.db.record(EV, 433920000, now - 600)
        sid = self.db.scan_start("tpms-315", [{"freq_hz": 315000000, "minutes": 1}], now - 60)
        self.db.record(dict(EV, model="Schrader", id=9003), 315000000, now - 30)
        heard = self.db.heard_between(now - 60, now, 315000000)
        self.assertEqual(heard, {"devices": ["Schrader|9003|A"], "packets": 1})
        self.db.scan_update(sid, status="done", results={"0": dict(heard, freq_hz=315000000)}, ended=now)
        s = self.db.scans()[0]
        self.assertEqual(s["status"], "done")
        self.assertEqual(s["results"]["0"]["devices"], ["Schrader|9003|A"])
        self.assertEqual(self.db.device("Schrader|9003|A")["bands"][0]["freq_hz"], 315000000)

    def test_label(self):
        self.db.record(EV, 433920000)
        self.db.set_label("Acurite-Tower|9001|A", "Test label", "a note", None)
        self.assertEqual(self.db.counts()["pending_adoptions"], 1)
        self.db.set_label("Acurite-Tower|9001|A", None, None, True)
        self.assertEqual(self.db.counts()["pending_adoptions"], 0)


if __name__ == "__main__":
    unittest.main()
