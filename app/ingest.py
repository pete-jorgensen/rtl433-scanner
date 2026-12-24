"""ingest.py — subscribe to the receiver's JSON event stream and record every packet.

One MQTT connection, owned by this thread only (mqtt_min reads packets off the socket in
both publish() and read_message(); see its header). It also carries the project's command
topic, because a subscriber is what a command needs; the *acks* go out on the publisher's
connection through `state.enqueue_publish`.
"""
from __future__ import annotations

import json
import logging
import threading
import time

from mqtt_min import Mqtt, MqttError

log = logging.getLogger("ingest")


class Ingest(threading.Thread):
    def __init__(self, cfg, db, state):
        super().__init__(name="ingest", daemon=True)
        self.cfg, self.db, self.state = cfg, db, state
        self.stop_ev = threading.Event()

    def run(self):
        backoff = 2
        while not self.stop_ev.is_set():
            try:
                self._session()
                backoff = 2
            except (MqttError, OSError) as e:
                log.warning("mqtt: %s -- reconnecting in %ss", e, backoff)
                self.state.mqtt_ok = False
                self.stop_ev.wait(backoff)
                backoff = min(backoff * 2, 30)

    def _session(self):
        c = self.cfg
        m = Mqtt(c.mqtt_host, c.mqtt_port, c.mqtt_user, c.mqtt_pass,
                 client_id="%s-sub" % c.slug, keepalive=60,
                 tls=c.mqtt_tls, cafile=c.mqtt_cafile)
        with m:
            rc = m.subscribe(c.events_topic, qos=0)
            if rc >= 0x80:
                raise MqttError("subscribe %s refused: 0x%02x (ACL?)" % (c.events_topic, rc))
            rc = m.subscribe("%s/cmd/#" % c.slug, qos=1)
            if rc >= 0x80:
                raise MqttError("subscribe %s/cmd/# refused: 0x%02x" % (c.slug, rc))
            log.info("subscribed to %s and %s/cmd/#", c.events_topic, c.slug)
            self.state.mqtt_ok = True
            last_ping = time.time()
            while not self.stop_ev.is_set():
                msg = m.read_message(timeout=5)
                now = time.time()
                if now - last_ping > 25:
                    m.ping()
                    last_ping = now
                if msg is None:
                    continue
                topic, payload = msg
                if topic == c.events_topic:
                    self._event(payload)
                elif topic.startswith(c.slug + "/cmd/"):
                    self.state.handle_command(topic.rsplit("/", 1)[1], payload)

    def _event(self, payload: bytes):
        try:
            ev = json.loads(payload.decode("utf-8"))
        except ValueError:
            log.debug("non-JSON event dropped: %r", payload[:80])
            return
        if not isinstance(ev, dict):
            return
        key = self.db.record(ev, self.state.current_freq_hz())
        if key:
            self.state.note_packet(key)
