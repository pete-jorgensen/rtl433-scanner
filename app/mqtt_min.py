#!/usr/bin/env python3
"""mqtt_min.py — a dependency-free MQTT 5.0 client, enough to publish and self-test.

Why not paho-mqtt: this runs on small single-board hosts with no project venv, where a
`pip install` into the system python is exactly the kind of host-specific mutation the
tree's portability rule exists to avoid. Publishing a few hundred small retained messages
needs about 200 lines of protocol, so it ships here instead of becoming a deployment
dependency.

MQTT **5.0** rather than 3.1.1 on purpose: v5 PUBACK carries a reason code, so a publish
that an ACL denies is *observable* (`0x87 Not authorized`) instead of being silently
dropped. That is what lets a caller prove an ACL actually bites rather
than merely existing.


Library use:

    from mqtt_min import Mqtt
    with Mqtt(broker_host, user="publisher", password=pw, client_id="publisher-1",
              will=("publisher/availability", "offline", True)) as m:   # retained LWT
        m.publish("publisher/availability", "online", retain=True)
        m.publish("publisher/status/health", "ok", retain=True)

CLI use (self-tests):

    python3 mqtt_min.py --host H --user U --password P --topic T --payload X [--retain]
    python3 mqtt_min.py ... --expect-ok        # exit 1 unless the broker acked success
    python3 mqtt_min.py ... --expect-denied    # exit 1 unless the broker refused it
"""

from __future__ import annotations

import socket
import struct
import sys

# PUBACK / CONNACK reason codes we care about
RC_SUCCESS = 0x00
RC_NO_MATCHING_SUBSCRIBERS = 0x10          # success as far as we are concerned
RC_NOT_AUTHORIZED = 0x87
RC_TOPIC_NAME_INVALID = 0x90

_OK_CODES = (RC_SUCCESS, RC_NO_MATCHING_SUBSCRIBERS)


class MqttError(RuntimeError):
    pass


def _varint(n: int) -> bytes:
    out = b""
    while True:
        b = n % 128
        n //= 128
        out += bytes([b | (0x80 if n else 0)])
        if not n:
            return out


def _str(s: str) -> bytes:
    b = s.encode("utf-8")
    return struct.pack(">H", len(b)) + b


class Mqtt:
    def __init__(self, host, port=1883, user=None, password=None, client_id="mqtt-min",
                 keepalive=60, timeout=10, will=None):
        """will = (topic, payload, retain[, qos]) — the broker publishes it when this
        client dies without a DISCONNECT; a retained availability topic is the usual use."""
        self.host, self.port = host, port
        self.user, self.password = user, password
        self.client_id, self.keepalive, self.timeout = client_id, keepalive, timeout
        self.will = will
        self.sock = None
        self._pid = 0

    # -- framing --------------------------------------------------------------
    def _send(self, pkt):
        self.sock.sendall(pkt)

    def _recv_exact(self, n):
        buf = b""
        while len(buf) < n:
            chunk = self.sock.recv(n - len(buf))
            if not chunk:
                raise MqttError("connection closed by broker")
            buf += chunk
        return buf

    def _recv_packet(self):
        """-> (packet_type, flags, body bytes)"""
        b0 = self._recv_exact(1)[0]
        mult, length = 1, 0
        while True:
            b = self._recv_exact(1)[0]
            length += (b & 0x7F) * mult
            if not (b & 0x80):
                break
            mult *= 128
            if mult > 128 ** 3:
                raise MqttError("malformed remaining length")
        return b0 >> 4, b0 & 0x0F, self._recv_exact(length)

    def _next_pid(self):
        self._pid = self._pid % 65535 + 1
        return self._pid

    # -- session --------------------------------------------------------------
    def connect(self):
        self.sock = socket.create_connection((self.host, self.port), timeout=self.timeout)
        flags = 0x02                                   # clean start
        if self.user:
            flags |= 0x80
        if self.password:
            flags |= 0x40
        if self.will:
            wtopic, wpayload, wretain = self.will[:3]
            wqos = self.will[3] if len(self.will) > 3 else 1
            flags |= 0x04 | (wqos << 3) | (0x20 if wretain else 0)
        vh = _str("MQTT") + bytes([5, flags]) + struct.pack(">H", self.keepalive)
        vh += _varint(0)                               # no CONNECT properties
        payload = _str(self.client_id)
        if self.will:
            if isinstance(wpayload, str):
                wpayload = wpayload.encode("utf-8")
            payload += _varint(0)                      # no Will properties
            payload += _str(wtopic) + struct.pack(">H", len(wpayload)) + wpayload
        if self.user:
            payload += _str(self.user)
        if self.password:
            payload += _str(self.password)
        body = vh + payload
        self._send(bytes([0x10]) + _varint(len(body)) + body)

        ptype, _, body = self._recv_packet()
        if ptype != 2:
            raise MqttError("expected CONNACK, got packet type %d" % ptype)
        rc = body[1]
        if rc != RC_SUCCESS:
            raise MqttError("CONNACK refused: reason 0x%02x%s"
                            % (rc, " (not authorized)" if rc in (0x87, 0x86) else ""))
        return self

    def publish(self, topic, payload, qos=1, retain=False):
        """Publish and, at QoS 1, return the broker's PUBACK reason code."""
        if isinstance(payload, str):
            payload = payload.encode("utf-8")
        head = 0x30 | (qos << 1) | (1 if retain else 0)
        vh = _str(topic)
        pid = None
        if qos:
            pid = self._next_pid()
            vh += struct.pack(">H", pid)
        vh += _varint(0)                               # no PUBLISH properties
        body = vh + payload
        self._send(bytes([head]) + _varint(len(body)) + body)
        if not qos:
            return RC_SUCCESS
        while True:
            ptype, _, body = self._recv_packet()
            if ptype == 4:                             # PUBACK
                got_pid = struct.unpack(">H", body[:2])[0]
                if got_pid != pid:
                    continue
                # remaining length 2 means "success, no properties"
                return body[2] if len(body) > 2 else RC_SUCCESS
            if ptype == 14:                            # DISCONNECT from broker
                raise MqttError("broker disconnected us: reason 0x%02x"
                                % (body[0] if body else 0))

    def subscribe(self, topic_filter, qos=0):
        pid = self._next_pid()
        body = struct.pack(">H", pid) + _varint(0) + _str(topic_filter) + bytes([qos])
        self._send(bytes([0x82]) + _varint(len(body)) + body)
        ptype, _, body = self._recv_packet()
        if ptype != 9:
            raise MqttError("expected SUBACK, got %d" % ptype)
        return body[-1]                                # reason code of the single filter

    def read_message(self, timeout=5):
        """-> (topic, payload) for the next PUBLISH, or None on timeout."""
        self.sock.settimeout(timeout)
        try:
            while True:
                ptype, flags, body = self._recv_packet()
                if ptype != 3:
                    continue
                tlen = struct.unpack(">H", body[:2])[0]
                topic = body[2:2 + tlen].decode("utf-8")
                rest = body[2 + tlen:]
                if (flags >> 1) & 3:                   # qos > 0 -> packet id present
                    rest = rest[2:]
                # skip properties
                mult, plen, i = 1, 0, 0
                while True:
                    b = rest[i]; i += 1
                    plen += (b & 0x7F) * mult
                    if not (b & 0x80):
                        break
                    mult *= 128
                return topic, rest[i + plen:]
        except socket.timeout:
            return None
        finally:
            self.sock.settimeout(self.timeout)

    def ping(self):
        """Send PINGREQ. A client that only LISTENS never sends anything, and the broker
        drops a silent connection at 1.5x keepalive -- so a subscriber loop must call this
        at least every keepalive/2 seconds. The PINGRESP is consumed by whichever read
        comes next (read_message / publish skip non-matching packet types).
        One thread per connection: publish() and read_message() both read packets off the
        same socket, so a subscribed connection must not also be published to from another
        thread (the PUBACK wait would swallow an incoming PUBLISH). A daemon opens two."""
        self._send(bytes([0xC0, 0x00]))

    def disconnect(self):
        try:
            if self.sock:
                self._send(bytes([0xE0, 0x00]))
        except OSError:
            pass
        finally:
            if self.sock:
                self.sock.close()
            self.sock = None

    def __enter__(self):
        return self.connect()

    def __exit__(self, *exc):
        self.disconnect()


def _main(argv):
    import argparse
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--host", required=True)
    ap.add_argument("--port", type=int, default=1883)
    ap.add_argument("--user")
    ap.add_argument("--password")
    ap.add_argument("--client-id", default="mqtt-min-cli")
    ap.add_argument("--topic", required=True)
    ap.add_argument("--payload", default="")
    ap.add_argument("--retain", action="store_true")
    ap.add_argument("--expect-ok", action="store_true", help="exit 1 unless acked success")
    ap.add_argument("--expect-denied", action="store_true", help="exit 1 unless refused")
    a = ap.parse_args(argv)

    try:
        with Mqtt(a.host, a.port, a.user, a.password, a.client_id) as m:
            rc = m.publish(a.topic, a.payload, qos=1, retain=a.retain)
    except MqttError as e:
        if a.expect_denied:
            print("DENIED at connect: %s" % e)
            return 0
        print("ERROR: %s" % e, file=sys.stderr)
        return 1

    ok = rc in _OK_CODES
    label = "ok" if ok else ("DENIED (not authorized)" if rc == RC_NOT_AUTHORIZED
                             else "refused 0x%02x" % rc)
    print("publish %-45s -> %s" % (a.topic, label))
    if a.expect_ok and not ok:
        print("FAIL: expected the broker to accept this publish", file=sys.stderr)
        return 1
    if a.expect_denied and ok:
        print("FAIL: expected the broker to REFUSE this publish — the ACL is not biting",
              file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(_main(sys.argv[1:]))
