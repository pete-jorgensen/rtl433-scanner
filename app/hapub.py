"""hapub.py — the Home Assistant surface: rollup entities only, never one per transmitter.

Slug `rtl433scan`. Every entity: unique_id `rtl433scan_<object>`, explicit default_entity_id,
one device, origin, availability = retained LWT on rtl433scan/availability AND
expire_after = 3x the publish interval. Discovery configs are retained and re-sent on
every connect. No per-transmitter entities here, deliberately: a receiver hears the
neighbourhood as well as your own sensors, so turning discoveries into entities is left to
a separate bridge with an explicit allowlist. This service publishes COUNTS and the
scanning state; the web UI is the table.

Owns the PUBLISHER connection. Other threads hand it work through a queue
(state.enqueue_publish): acks for commands, and "publish now" nudges.
"""
from __future__ import annotations

import json
import logging
import queue
import threading
import time

from mqtt_min import Mqtt, MqttError

log = logging.getLogger("hapub")

VERSION = "0.1"


class Publisher(threading.Thread):
    def __init__(self, cfg, db, state):
        super().__init__(name="hapub", daemon=True)
        self.cfg, self.db, self.state = cfg, db, state
        self.q: "queue.Queue[tuple]" = queue.Queue()
        self.stop_ev = threading.Event()

    # ------------------------------------------------------------ discovery
    def _device(self):
        return {"identifiers": [self.cfg.slug], "name": "rtl_433 Scanner",
                "manufacturer": "rtl433-scanner", "model": "rtl433-scanner",
                "sw_version": VERSION, "configuration_url": "http://%s:%d/" % (self.cfg.hostname, self.cfg.port)}

    def _configs(self) -> list[tuple[str, dict]]:
        s = self.cfg.slug
        base = {"availability_topic": "%s/availability" % s, "device": self._device(),
                "origin": {"name": "rtl433-scanner", "sw_version": VERSION}}
        exp = self.cfg.publish_interval * 3

        def sensor(obj, name, **kw):
            # default_entity_id, not object_id: recent HA ignores `object_id` in discovery
            # and derives the id from device name + entity name (sensor.rtl_433_scanner_health).
            # The registry keys on unique_id, so a rename sticks either way.
            c = dict(base, name=name, unique_id="%s_%s" % (s, obj),
                     default_entity_id="sensor.%s_%s" % (s, obj),
                     state_topic="%s/state/%s" % (s, obj), **kw)
            if kw.get("device_class") != "timestamp" and "expire_after" not in kw:
                c["expire_after"] = exp
            return ("%s/sensor/%s/%s_%s/config" % (self.cfg.discovery_prefix, s, s, obj), c)

        out = [
            ("%s/binary_sensor/%s/%s_scanning/config" % (self.cfg.discovery_prefix, s, s),
             dict(base, name="Scanning", unique_id="%s_scanning" % s,
                  default_entity_id="binary_sensor.%s_scanning" % s,
                  state_topic="%s/state/scanning" % s, json_attributes_topic="%s/attr/scanning" % s,
                  device_class="running", icon="mdi:radar")),
            sensor("health", "Health", icon="mdi:heart-pulse"),
            sensor("devices_24h", "Devices heard 24h", state_class="measurement", icon="mdi:access-point"),
            sensor("new_24h", "New devices 24h", state_class="measurement", icon="mdi:new-box"),
            sensor("packets_24h", "Packets 24h", state_class="measurement", icon="mdi:counter"),
            sensor("pending_adoptions", "Awaiting adoption", state_class="measurement", icon="mdi:home-import-outline"),
            sensor("receiver_frequency", "Receiver frequency", unit_of_measurement="MHz",
                   state_class="measurement", icon="mdi:sine-wave", suggested_display_precision=2),
            sensor("last_publish", "Last publish", device_class="timestamp", entity_category="diagnostic"),
        ]
        return out

    # ---------------------------------------------------------------- state
    def _state(self) -> list[tuple[str, str, bool]]:
        s = self.cfg.slug
        c = self.db.counts()
        cur = self.state.scan.current
        freq = self.state.current_freq_hz()
        now = time.strftime("%Y-%m-%dT%H:%M:%S%z")
        scanning = "ON" if cur else "OFF"
        attrs = {"preset": cur["preset"], "step": cur["step"] + 1, "steps": cur["steps"],
                 "frequency_mhz": round(cur["freq_hz"] / 1e6, 3),
                 "ends_at": time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(cur["ends_at"]))} if cur else {}
        msgs = [
            ("%s/state/scanning" % s, scanning, True),
            ("%s/attr/scanning" % s, json.dumps(attrs), True),
            ("%s/state/health" % s, self.state.health(), True),
            ("%s/state/devices_24h" % s, str(c["devices_24h"]), True),
            ("%s/state/new_24h" % s, str(c["new_24h"]), True),
            ("%s/state/packets_24h" % s, str(c["packets_24h"]), True),
            ("%s/state/pending_adoptions" % s, str(c["pending_adoptions"]), True),
            ("%s/state/receiver_frequency" % s, "%.3f" % (freq / 1e6) if freq else "", True),
            ("%s/state/last_publish" % s, now, True),
        ]
        return msgs

    # ------------------------------------------------------------------ run
    def run(self):
        backoff = 2
        while not self.stop_ev.is_set():
            try:
                self._session()
                backoff = 2
            except (MqttError, OSError) as e:
                log.warning("publisher mqtt: %s -- reconnecting in %ss", e, backoff)
                self.stop_ev.wait(backoff)
                backoff = min(backoff * 2, 30)

    def _session(self):
        c = self.cfg
        m = Mqtt(c.mqtt_host, c.mqtt_port, c.mqtt_user, c.mqtt_pass, client_id="%s-pub" % c.slug,
                 keepalive=60, will=("%s/availability" % c.slug, "offline", True),
                 tls=c.mqtt_tls, cafile=c.mqtt_cafile)
        with m:
            for topic, cfgd in self._configs():
                rc = m.publish(topic, json.dumps(cfgd), qos=1, retain=True)
                if rc >= 0x80:
                    raise MqttError("discovery publish %s refused 0x%02x (ACL?)" % (topic, rc))
            m.publish("%s/availability" % c.slug, "online", qos=1, retain=True)
            log.info("discovery published (%d entities)", len(self._configs()))
            self._publish_state(m)
            next_pub = time.time() + c.publish_interval
            last_ping = time.time()
            while not self.stop_ev.is_set():
                try:
                    item = self.q.get(timeout=1.0)
                except queue.Empty:
                    item = None
                if item:
                    kind = item[0]
                    if kind == "publish":
                        _, topic, payload, retain = item
                        m.publish(topic, payload, qos=1, retain=retain)
                    elif kind == "now":
                        self._publish_state(m)
                        next_pub = time.time() + c.publish_interval
                now = time.time()
                if now >= next_pub:
                    self._publish_state(m)
                    next_pub = now + c.publish_interval
                    last_ping = now
                elif now - last_ping > 25:
                    m.ping()
                    last_ping = now

    def _publish_state(self, m):
        for topic, payload, retain in self._state():
            m.publish(topic, payload, qos=0, retain=retain)

    def shutdown_offline(self):
        """Best effort at exit: a clean disconnect does not fire the LWT."""
        try:
            with Mqtt(self.cfg.mqtt_host, self.cfg.mqtt_port, self.cfg.mqtt_user, self.cfg.mqtt_pass,
                      client_id="%s-bye" % self.cfg.slug,
                      tls=self.cfg.mqtt_tls, cafile=self.cfg.mqtt_cafile) as m:
                m.publish("%s/availability" % self.cfg.slug, "offline", qos=1, retain=True)
        except (MqttError, OSError):
            pass
