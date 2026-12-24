#!/usr/bin/env python3
"""scanner.py — rtl433-scanner: record every device the rtl_433 receiver hears, serve it,
and run time-boxed band scans through the receiver's own /cmd API.

Threads: ingest (MQTT subscriber), hapub (MQTT publisher + HA discovery), http server,
and a scan thread while a scan runs. State shared through `State` (locks where it
matters; counters are plain ints read for display only).

Config is environment only (see .env.example); no address is hardcoded here.
"""
from __future__ import annotations

import json
import logging
import os
import signal
import sys
import threading
import time

from db import DB
from hapub import Publisher
from ingest import Ingest
from receiver import Receiver, ReceiverError
from scan import ScanEngine
from web import serve

log = logging.getLogger("scanner")


class Config:
    def __init__(self, env=os.environ):
        g = env.get
        self.rtl433_http = g("RTL433_HTTP", "").rstrip("/")
        self.mqtt_host = g("MQTT_HOST", "")
        # MQTT_TLS=1: TLS verified against the system CAs; MQTT_HOST must then be the
        # broker's NAME as in its certificate, not its IP. The port defaults to 8883 with TLS.
        self.mqtt_tls = g("MQTT_TLS", "").strip().lower() in ("1", "true", "yes", "on")
        self.mqtt_cafile = g("MQTT_CAFILE", "") or None
        self.mqtt_port = int(g("MQTT_PORT", "") or ("8883" if self.mqtt_tls else "1883"))
        self.mqtt_user = g("MQTT_USER", "") or None
        self.mqtt_pass = g("MQTT_PASS", "") or None
        self.events_topic = g("EVENTS_TOPIC", "rtl_433/events")
        self.slug = g("SLUG", "rtl433scan")
        # test hook: point discovery at a prefix HA does not watch (never in production)
        self.discovery_prefix = g("DISCOVERY_PREFIX", "homeassistant")
        self.home_freq = int(g("HOME_FREQ", "433920000"))
        self.home_sample_rate = int(g("HOME_SAMPLE_RATE", "250000"))
        self.scan_max_minutes = float(g("SCAN_MAX_MINUTES", "60"))
        self.packets_max = int(g("PACKETS_MAX", "200000"))
        self.packets_days = int(g("PACKETS_DAYS", "7"))
        self.publish_interval = int(g("PUBLISH_INTERVAL", "300"))
        self.port = int(g("PORT", "8434"))
        self.data_dir = g("DATA_DIR", "/data")
        self.hostname = g("HOSTNAME", "rtl433-scanner")
        missing = [k for k, v in (("RTL433_HTTP", self.rtl433_http), ("MQTT_HOST", self.mqtt_host)) if not v]
        if missing:
            sys.exit("missing required env: %s (see .env.example)" % ", ".join(missing))


class State:
    """What every thread needs to see: current frequency, health, audit, publish nudges."""

    def __init__(self, cfg: Config, db: DB, rx: Receiver):
        self.cfg, self.db, self.rx = cfg, db, rx
        self._freq = cfg.home_freq
        self._freq_checked = 0.0
        self.receiver_ok = False
        self.mqtt_ok = False
        self.started = time.time()
        self.packets_session = 0
        self.last_packet_ts = 0.0
        self.publisher: Publisher | None = None
        self.scan: ScanEngine | None = None
        self._audit_lock = threading.Lock()

    # ---- frequency: what the scan engine set, verified against the receiver periodically
    def current_freq_hz(self) -> int:
        return self._freq

    def set_freq(self, hz: int):
        self._freq = int(hz)

    def poll_receiver(self):
        """Called by the publisher cadence: is the /cmd API alive, and what does it say?"""
        try:
            f = self.rx.center_frequency()
            self.receiver_ok = f is not None
            if f is not None:
                self._freq = f
                self._freq_checked = time.time()
        except ReceiverError:
            self.receiver_ok = False

    def note_packet(self, key: str):
        self.packets_session += 1
        self.last_packet_ts = time.time()

    def health(self) -> str:
        if self.scan and self.scan.restore_failed:
            return "restore_failed"
        if not self.receiver_ok:
            return "receiver_unreachable"
        if not self.mqtt_ok:
            return "degraded"
        # quiet receiver: a typical 433 MHz sensor reports every ~16 s, so 10 min of silence is wrong
        if self.last_packet_ts and time.time() - self.last_packet_ts > 600 and not (self.scan and self.scan.current):
            return "degraded"
        return "ok"

    # ---- actions (named allowlist; every call audited)
    def handle_command(self, action: str, payload: bytes):
        try:
            args = json.loads(payload.decode("utf-8")) if payload else {}
        except ValueError:
            args = {}
        if not isinstance(args, dict):
            args = {}
        if action == "start_scan":
            ok, why = self.scan.start(str(args.get("preset", "")), "mqtt")
        elif action == "stop_scan":
            ok, why = self.scan.stop("mqtt")
        else:
            ok, why = False, "unknown action"
        self.ack(action, ok, why)

    def ack(self, action: str, ok: bool, why: str):
        self.enqueue_publish("%s/ack/%s" % (self.cfg.slug, action),
                             json.dumps({"accepted": ok, "reason": why, "ts": int(time.time())}), False)

    def audit(self, action: str, detail: dict):
        rec = dict(detail, action=action, ts=time.strftime("%Y-%m-%dT%H:%M:%S%z"))
        with self._audit_lock:
            try:
                with open(os.path.join(self.cfg.data_dir, "audit.jsonl"), "a") as f:
                    f.write(json.dumps(rec) + "\n")
            except OSError as e:
                log.warning("audit write failed: %s", e)
        log.info("audit %s %s", action, detail)

    # ---- publisher plumbing
    def enqueue_publish(self, topic: str, payload: str, retain: bool):
        if self.publisher:
            self.publisher.q.put(("publish", topic, payload, retain))

    def publish_now(self):
        self.poll_receiver()
        if self.publisher:
            self.publisher.q.put(("now",))

    # ---- the healthcheck's view
    def api_state(self) -> dict:
        c = self.db.counts()
        cur = self.scan.current if self.scan else None
        return {
            "receiver_ok": self.receiver_ok, "mqtt_ok": self.mqtt_ok,
            "health": self.health(), "freq_hz": self._freq,
            "home_freq_hz": self.cfg.home_freq, "scanning": bool(cur), "scan": cur,
            "restore_failed": bool(self.scan and self.scan.restore_failed),
            "last_error": self.scan.last_error if self.scan else None,
            "uptime_s": int(time.time() - self.started),
            "packets_session": self.packets_session, "last_packet_ts": self.last_packet_ts,
            "events_topic": self.cfg.events_topic, "counts": c,
        }


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    cfg = Config()
    os.makedirs(cfg.data_dir, exist_ok=True)
    db = DB(os.path.join(cfg.data_dir, "scanner.db"), cfg.packets_max, cfg.packets_days)
    rx = Receiver(cfg.rtl433_http)
    state = State(cfg, db, rx)
    scan = ScanEngine(cfg, db, rx, state)
    state.scan = scan

    # A previous life died mid-scan? Put the receiver back before anything else.
    marker = scan.stale_marker()
    state.poll_receiver()
    if marker or (state.receiver_ok and abs(state.current_freq_hz() - cfg.home_freq) > 1000):
        log.warning("start-up: receiver at %s Hz, stale scan marker=%s -> restoring",
                    state.current_freq_hz(), marker)
        scan.restore("start-up")
        scan._remove_marker()

    pub = Publisher(cfg, db, state)
    state.publisher = pub
    ing = Ingest(cfg, db, state)
    pub.start()
    ing.start()

    # periodic receiver poll at the publish cadence (the publisher reads state.receiver_ok)
    def poller():
        while True:
            state.poll_receiver()
            # during a scan the frequency is what people are watching: poll every 5 s
            time.sleep(5 if scan.current else min(60, cfg.publish_interval))
    threading.Thread(target=poller, name="poll", daemon=True).start()

    stopping = threading.Event()

    def on_term(signum, frame):
        if stopping.is_set():
            return
        stopping.set()
        log.info("signal %s: stopping", signum)
        if scan.running():
            scan.stop("signal")
            for _ in range(20):          # the scan thread restores on its way out
                if not scan.running():
                    break
                time.sleep(0.5)
        if abs(state.current_freq_hz() - cfg.home_freq) > 1000:
            scan.restore("shutdown")
        pub.shutdown_offline()
        os._exit(0)

    signal.signal(signal.SIGTERM, on_term)
    signal.signal(signal.SIGINT, on_term)

    log.info("serving on :%d, events from %s, receiver %s", cfg.port, cfg.events_topic, cfg.rtl433_http)
    serve(cfg, db, state, scan)


if __name__ == "__main__":
    main()
