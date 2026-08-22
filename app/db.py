"""db.py — the device inventory: SQLite, one connection behind one lock.

SQLite rather than an append-only log because the whole point of this service is the
*query* ("what have I heard in the last day that I cannot account for?"), and a busy
433 MHz band is ~15k packets a day. WAL mode, a single shared connection, every call under
`_lock`, so the ingest thread, the publisher and the web handlers never interleave
statements.
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time

SCHEMA = """
CREATE TABLE IF NOT EXISTS devices (
    key         TEXT PRIMARY KEY,          -- model|id|channel
    model       TEXT NOT NULL,
    dev_id      TEXT,
    channel     TEXT,
    first_seen  REAL NOT NULL,
    last_seen   REAL NOT NULL,
    packets     INTEGER NOT NULL DEFAULT 0,
    freq_hz     INTEGER,                   -- band it was LAST heard on
    protocol    INTEGER,
    fields      TEXT NOT NULL DEFAULT '[]',-- JSON list of field names ever seen
    last_payload TEXT,
    rssi_sum    REAL DEFAULT 0, rssi_n INTEGER DEFAULT 0,
    rssi_min    REAL, rssi_max REAL,
    snr_sum     REAL DEFAULT 0, snr_n INTEGER DEFAULT 0,
    noise_sum   REAL DEFAULT 0, noise_n INTEGER DEFAULT 0,
    label       TEXT,
    note        TEXT,
    adopted     INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS packets (
    ts          REAL NOT NULL,
    device_key  TEXT NOT NULL,
    freq_hz     INTEGER,
    rssi        REAL, snr REAL, noise REAL,
    payload     TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS packets_dev_ts ON packets(device_key, ts);
CREATE INDEX IF NOT EXISTS packets_ts ON packets(ts);
CREATE TABLE IF NOT EXISTS device_freq (
    device_key  TEXT NOT NULL,
    freq_hz     INTEGER NOT NULL,
    first_seen  REAL NOT NULL,
    last_seen   REAL NOT NULL,
    packets     INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (device_key, freq_hz)
);
CREATE TABLE IF NOT EXISTS scans (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    preset      TEXT NOT NULL,
    started     REAL NOT NULL,
    ended       REAL,
    status      TEXT NOT NULL,             -- running|done|aborted|restore_failed
    plan        TEXT NOT NULL,             -- JSON steps as run
    results     TEXT NOT NULL DEFAULT '{}' -- JSON {step_index: {freq_hz, devices, packets}}
);
"""

META_KEYS = ("time", "model", "id", "channel", "mic", "mod", "freq", "freq1", "freq2",
             "rssi", "snr", "noise", "protocol", "subtype", "type", "raw_msg")


def device_key(ev: dict) -> str | None:
    model = ev.get("model")
    if not model:
        return None
    return "%s|%s|%s" % (model, ev.get("id", ""), ev.get("channel", ""))


class DB:
    def __init__(self, path: str, packets_max: int = 200_000, packets_days: int = 7):
        self._lock = threading.Lock()
        self.conn = sqlite3.connect(path, check_same_thread=False, timeout=30)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.conn.executescript(SCHEMA)
        self.packets_max = packets_max
        self.packets_days = packets_days
        self._last_prune = 0.0

    # ---------------------------------------------------------------- ingest
    def record(self, ev: dict, freq_hz: int | None, ts: float | None = None) -> str | None:
        """Store one rtl_433 event. Returns the device key, or None if not a device."""
        key = device_key(ev)
        if not key:
            return None
        ts = ts or time.time()
        rssi, snr, noise = ev.get("rssi"), ev.get("snr"), ev.get("noise")
        fields = sorted(k for k in ev if k not in META_KEYS)
        payload = json.dumps(ev, separators=(",", ":"))
        with self._lock, self.conn:
            row = self.conn.execute("SELECT fields FROM devices WHERE key=?", (key,)).fetchone()
            if row is None:
                self.conn.execute(
                    "INSERT INTO devices(key,model,dev_id,channel,first_seen,last_seen,packets,"
                    "freq_hz,protocol,fields,last_payload) VALUES(?,?,?,?,?,?,0,?,?,?,?)",
                    (key, ev["model"], str(ev.get("id", "")), str(ev.get("channel", "")),
                     ts, ts, freq_hz, ev.get("protocol"), json.dumps(fields), payload))
                known = set(fields)
            else:
                known = set(json.loads(row["fields"])) | set(fields)
            self.conn.execute(
                "UPDATE devices SET last_seen=?, packets=packets+1, freq_hz=COALESCE(?,freq_hz),"
                " protocol=COALESCE(?,protocol), fields=?, last_payload=?,"
                " rssi_sum=rssi_sum+COALESCE(?,0), rssi_n=rssi_n+(? IS NOT NULL),"
                " rssi_min=MIN(COALESCE(rssi_min,?),?), rssi_max=MAX(COALESCE(rssi_max,?),?),"
                " snr_sum=snr_sum+COALESCE(?,0), snr_n=snr_n+(? IS NOT NULL),"
                " noise_sum=noise_sum+COALESCE(?,0), noise_n=noise_n+(? IS NOT NULL)"
                " WHERE key=?",
                (ts, freq_hz, ev.get("protocol"), json.dumps(sorted(known)), payload,
                 rssi, rssi, rssi, rssi, rssi, rssi, snr, snr, noise, noise, key))
            self.conn.execute(
                "INSERT INTO packets(ts,device_key,freq_hz,rssi,snr,noise,payload)"
                " VALUES(?,?,?,?,?,?,?)", (ts, key, freq_hz, rssi, snr, noise, payload))
            if freq_hz:
                self.conn.execute(
                    "INSERT INTO device_freq(device_key,freq_hz,first_seen,last_seen,packets)"
                    " VALUES(?,?,?,?,1) ON CONFLICT(device_key,freq_hz) DO UPDATE SET"
                    " last_seen=excluded.last_seen, packets=packets+1", (key, freq_hz, ts, ts))
        if ts - self._last_prune > 3600:
            self.prune(ts)
        return key

    def prune(self, now: float | None = None):
        now = now or time.time()
        self._last_prune = now
        with self._lock, self.conn:
            self.conn.execute("DELETE FROM packets WHERE ts < ?", (now - 86400 * self.packets_days,))
            n = self.conn.execute("SELECT COUNT(*) FROM packets").fetchone()[0]
            if n > self.packets_max:
                self.conn.execute(
                    "DELETE FROM packets WHERE rowid IN (SELECT rowid FROM packets ORDER BY ts"
                    " LIMIT ?)", (n - self.packets_max,))

    # ---------------------------------------------------------------- queries
    @staticmethod
    def _dev(row) -> dict:
        d = dict(row)
        d["fields"] = json.loads(d.pop("fields") or "[]")
        d["rssi_avg"] = (d["rssi_sum"] / d["rssi_n"]) if d.get("rssi_n") else None
        d["snr_avg"] = (d["snr_sum"] / d["snr_n"]) if d.get("snr_n") else None
        d["noise_avg"] = (d["noise_sum"] / d["noise_n"]) if d.get("noise_n") else None
        for k in ("rssi_sum", "rssi_n", "snr_sum", "snr_n", "noise_sum", "noise_n"):
            d.pop(k, None)
        d["last_payload"] = json.loads(d["last_payload"]) if d.get("last_payload") else {}
        return d

    def devices(self, since: float | None = None, sort: str = "last_seen") -> list[dict]:
        order = {"last_seen": "last_seen DESC", "packets": "packets DESC",
                 "first_seen": "first_seen DESC", "model": "model, dev_id"}.get(sort, "last_seen DESC")
        with self._lock:
            if since:
                rows = self.conn.execute("SELECT * FROM devices WHERE last_seen>=? ORDER BY " + order,
                                         (since,)).fetchall()
            else:
                rows = self.conn.execute("SELECT * FROM devices ORDER BY " + order).fetchall()
        return [self._dev(r) for r in rows]

    def device(self, key: str) -> dict | None:
        with self._lock:
            row = self.conn.execute("SELECT * FROM devices WHERE key=?", (key,)).fetchone()
            if row is None:
                return None
            d = self._dev(row)
            d["bands"] = [dict(r) for r in self.conn.execute(
                "SELECT freq_hz, first_seen, last_seen, packets FROM device_freq WHERE device_key=?"
                " ORDER BY last_seen DESC", (key,))]
            d["recent"] = [dict(r, payload=json.loads(r["payload"])) for r in self.conn.execute(
                "SELECT ts, freq_hz, rssi, snr, noise, payload FROM packets WHERE device_key=?"
                " ORDER BY ts DESC LIMIT 100", (key,))]
        return d

    def set_label(self, key: str, label: str | None, note: str | None, adopted: bool | None):
        with self._lock, self.conn:
            if label is not None:
                self.conn.execute("UPDATE devices SET label=? WHERE key=?", (label or None, key))
            if note is not None:
                self.conn.execute("UPDATE devices SET note=? WHERE key=?", (note or None, key))
            if adopted is not None:
                self.conn.execute("UPDATE devices SET adopted=? WHERE key=?", (1 if adopted else 0, key))

    def counts(self, now: float | None = None) -> dict:
        now = now or time.time()
        day = now - 86400
        with self._lock:
            c = self.conn
            return {
                "devices_total": c.execute("SELECT COUNT(*) FROM devices").fetchone()[0],
                "devices_24h": c.execute("SELECT COUNT(*) FROM devices WHERE last_seen>=?", (day,)).fetchone()[0],
                "new_24h": c.execute("SELECT COUNT(*) FROM devices WHERE first_seen>=?", (day,)).fetchone()[0],
                "packets_24h": c.execute("SELECT COUNT(*) FROM packets WHERE ts>=?", (day,)).fetchone()[0],
                "pending_adoptions": c.execute(
                    "SELECT COUNT(*) FROM devices WHERE label IS NOT NULL AND adopted=0").fetchone()[0],
                "last_packet": c.execute("SELECT MAX(ts) FROM packets").fetchone()[0],
            }

    # ---------------------------------------------------------------- scans
    def scan_start(self, preset: str, plan: list, ts: float | None = None) -> int:
        with self._lock, self.conn:
            cur = self.conn.execute(
                "INSERT INTO scans(preset,started,status,plan) VALUES(?,?,'running',?)",
                (preset, ts or time.time(), json.dumps(plan)))
            return int(cur.lastrowid or 0)

    def scan_update(self, scan_id: int, status: str | None = None, results: dict | None = None,
                    ended: float | None = None):
        with self._lock, self.conn:
            if status:
                self.conn.execute("UPDATE scans SET status=? WHERE id=?", (status, scan_id))
            if results is not None:
                self.conn.execute("UPDATE scans SET results=? WHERE id=?", (json.dumps(results), scan_id))
            if ended:
                self.conn.execute("UPDATE scans SET ended=? WHERE id=?", (ended, scan_id))

    def scans(self, limit: int = 30) -> list[dict]:
        with self._lock:
            rows = self.conn.execute("SELECT * FROM scans ORDER BY started DESC LIMIT ?", (limit,)).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["plan"] = json.loads(d["plan"])
            d["results"] = json.loads(d["results"] or "{}")
            out.append(d)
        return out

    def heard_between(self, t0: float, t1: float, freq_hz: int | None = None) -> dict:
        """Devices and packet count heard in a window (a scan step's result)."""
        with self._lock:
            q = "SELECT device_key, COUNT(*) n FROM packets WHERE ts>=? AND ts<?"
            args = [t0, t1]
            if freq_hz:
                q += " AND freq_hz=?"
                args.append(freq_hz)
            rows = self.conn.execute(q + " GROUP BY device_key", args).fetchall()
        return {"devices": [r["device_key"] for r in rows], "packets": sum(r["n"] for r in rows)}
