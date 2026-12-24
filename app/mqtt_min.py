#!/usr/bin/env python3
"""mqtt_min.py — a dependency-free MQTT 5.0 client, enough to publish and self-test.

Why not paho-mqtt: this runs on small single-board hosts with no project venv, where a
`pip install` into the system python is exactly the kind of host-specific mutation a
self-contained deployment avoids. Publishing a few hundred small retained messages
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

    MQTT_PASSWORD=P python3 mqtt_min.py --host H --user U --topic T --payload X [--retain]
    python3 mqtt_min.py ... --expect-ok        # exit 1 unless the broker acked success
    python3 mqtt_min.py ... --expect-denied    # exit 1 unless the broker refused it
    python3 mqtt_min.py --host mqtt.example --port 8883 --tls ...   # over TLS

TLS is opt-in (`tls=True`): the system trust store and hostname verification by default, so
connect by the broker's NAME, not its IP. `cafile` REPLACES the system store with a
private CA bundle (Python's `create_default_context` semantics).
"""

from __future__ import annotations

import socket
import ssl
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


# DISCONNECT reason codes a broker sends when it drops us mid-session (MQTT 5 §3.14.2.1)
DISCONNECT_REASONS = {0x80: "unspecified error", 0x81: "malformed packet", 0x82: "protocol error",
                      0x87: "not authorized", 0x8F: "topic filter invalid", 0x90: "topic name invalid",
                      0x97: "quota exceeded", 0x8E: "session taken over (another client, same id)"}


def _disconnect_error(body) -> MqttError:
    rc = body[0] if body else 0
    return MqttError("broker disconnected us: reason 0x%02x%s"
                     % (rc, " (%s)" % DISCONNECT_REASONS[rc] if rc in DISCONNECT_REASONS else ""))


def filter_error(topic_filter: str):
    """Why a topic filter is invalid (MQTT 5 §4.7), or None. Mosquitto answers an invalid one by
    dropping the session, which reads as "expected SUBACK, got 14"."""
    if not topic_filter:
        return "empty topic filter"
    levels = topic_filter.split("/")
    for n, lvl in enumerate(levels):
        if "#" in lvl and (lvl != "#" or n != len(levels) - 1):
            return ("'#' must be a whole level and the last one%s"
                    % (" - did you mean %r?" % topic_filter.replace("#", "/#")
                       if lvl.endswith("#") and lvl != "#" and lvl.count("#") == 1 else ""))
        if "+" in lvl and lvl != "+":
            return "'+' must be a whole level"
    return None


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
                 keepalive=60, timeout=10, will=None, tls=False, cafile=None):
        """will = (topic, payload, retain[, qos]) — the broker publishes it when this
        client dies without a DISCONNECT; a retained availability topic is the usual use.
        tls = wrap the connection in TLS, verified against the system trust store (or only
        `cafile`, if given) with `host` as the expected name."""
        self.host, self.port = host, port
        self.tls, self.cafile = tls, cafile
        self.user, self.password = user, password
        self.client_id, self.keepalive, self.timeout = client_id, keepalive, timeout
        self.will = will
        self.sock = None
        self._pid = 0
        # ⚠️ PUBLISHes that arrived while `subscribe()` was waiting for its SUBACK. Subscribing
        #    to a topic with a RETAINED message makes the broker send it immediately, so on a
        #    multi-topic subscriber one lands mid-handshake. They are kept in order and
        #    `read_message()` drains them before touching the socket.
        self._early = []
        self.last_retain = False   # RETAIN flag of the message read_message() last returned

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

    def _recv_packet(self, b0=None):
        """-> (packet_type, flags, body bytes). B0: the packet's first byte, when the caller read it.

        ⛔ A TIMEOUT AFTER THE FIRST BYTE IS A BROKEN STREAM, NEVER "NO MESSAGE". The bytes read
        so far are gone, so the next read starts inside this packet and decodes garbage. It is
        raised as MqttError (the caller reconnects), never as socket.timeout, which read_message
        takes as "nothing arrived"."""
        if b0 is None:
            b0 = self._recv_exact(1)[0]
        try:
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
        except socket.timeout:
            raise MqttError("a packet stopped part-way (no byte in %s s): the stream lost its framing; "
                            "reconnect" % self.sock.gettimeout()) from None

    def _next_pid(self):
        self._pid = self._pid % 65535 + 1
        return self._pid

    # -- session --------------------------------------------------------------
    def connect(self):
        self.sock = socket.create_connection((self.host, self.port), timeout=self.timeout)
        if self.tls:
            ctx = ssl.create_default_context(cafile=self.cafile)
            self.sock = ctx.wrap_socket(self.sock, server_hostname=self.host)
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
        """Publish and, at QoS 1, return the broker's PUBACK reason code.

        ⛔ AN INBOUND PUBLISH ARRIVING WHILE WE WAIT FOR OUR PUBACK IS KEPT, NOT DROPPED. A
        client that subscribes and publishes on one socket is in this loop for the whole round
        trip, and a delivery dropped here is lost with no ack and no error.
        """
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
            ptype, flags, body = self._recv_packet()
            if ptype == 4:                             # PUBACK
                got_pid = struct.unpack(">H", body[:2])[0]
                if got_pid != pid:
                    continue
                # remaining length 2 means "success, no properties"
                return body[2] if len(body) > 2 else RC_SUCCESS
            if ptype == 3:                             # an inbound PUBLISH, mid-round-trip
                # ⛔ KEEP IT. `read_message()` drains this queue before touching the socket,
                #    so the delivery is late rather than lost. Dropping it trades a loud
                #    failure for a silent one -- which for a command topic means a press that
                #    is acknowledged nowhere and logged nowhere.
                self._early.append((flags, body))
                continue
            if ptype == 14:                            # DISCONNECT from broker
                raise _disconnect_error(body)

    def subscribe(self, topic_filter, qos=0):
        """Subscribe to one filter and return its reason code.

        ⛔ A PUBLISH ARRIVING BEFORE THE SUBACK IS NORMAL, NOT AN ERROR. Subscribing to a topic
        that carries a RETAINED message makes the broker send that message at once, so it can
        arrive ahead of a SUBACK. It is kept, and `read_message()` drains the queue before it
        touches the socket.
        """
        why = filter_error(topic_filter)
        if why:
            raise MqttError("invalid topic filter %r: %s" % (topic_filter, why))
        pid = self._next_pid()
        body = struct.pack(">H", pid) + _varint(0) + _str(topic_filter) + bytes([qos])
        self._send(bytes([0x82]) + _varint(len(body)) + body)
        while True:
            ptype, flags, body = self._recv_packet()
            if ptype == 9:
                return body[-1]                        # reason code of the single filter
            if ptype == 3:
                self._early.append((flags, body))
                continue
            if ptype == 14:
                raise _disconnect_error(body)
            raise MqttError("expected SUBACK, got %d" % ptype)

    def read_message(self, timeout=5):
        """-> (topic, payload) for the next PUBLISH, or None on timeout.

        ⚠️ THE QUEUE IS DRAINED FIRST. A PUBLISH that arrived while `subscribe()` was waiting
        for its SUBACK is held there; going to the socket first would deliver messages out of
        order and, for a retained value, could mean never delivering it at all.
        """
        while self._early:
            flags, body = self._early.pop(0)
            got = self._decode_publish(flags, body)
            if got is not None:
                return got
        # TIMEOUT bounds only the wait for a packet's first byte. The rest of the packet is read
        # with the connection's own timeout: because a short TIMEOUT that expires mid-packet
        # would lose the bytes read so far and the stream's framing (_recv_packet).
        try:
            while True:
                self.sock.settimeout(timeout)
                try:
                    b0 = self._recv_exact(1)[0]
                except socket.timeout:
                    return None
                self.sock.settimeout(self.timeout)
                ptype, flags, body = self._recv_packet(b0)
                if ptype != 3:
                    continue
                got = self._decode_publish(flags, body)
                if got is not None:
                    return got
        finally:
            self.sock.settimeout(self.timeout)

    def _decode_publish(self, flags, body):
        """One PUBLISH -> (topic, payload). ⛔ THE ONLY DECODER, used by both paths.

        A copy of this in `subscribe()` for its buffered packets would be a second place to
        forget the PUBACK below, which fails silently and looks like a drained topic.
        """
        # RETAIN on a delivered PUBLISH = it is the broker's stored message, sent because we
        # subscribed (live traffic arrives with it clear). A caller that clears retained
        # messages needs that distinction; kept as an attribute so read_message()'s return shape stays the same.
        self.last_retain = bool(flags & 1)
        tlen = struct.unpack(">H", body[:2])[0]
        topic = body[2:2 + tlen].decode("utf-8")
        rest = body[2 + tlen:]
        qos = (flags >> 1) & 3
        if qos:                                        # qos > 0 -> packet id present
            pid = struct.unpack(">H", rest[:2])[0]
            rest = rest[2:]
            # ⛔ ACKNOWLEDGE IT, OR THE BROKER STOPS AT ITS INFLIGHT WINDOW.
            # A QoS-1 PUBLISH is owed a PUBACK. Without one mosquitto holds the message as
            # in-flight and, at `max_inflight_messages` (DEFAULT 20), simply stops sending --
            # no error, no disconnect, no warning. A subscriber then reads exactly 20 messages
            # and looks like it has drained the topic.
            if qos == 1:
                self._send(b"\x40\x02" + struct.pack(">H", pid))
        # skip properties
        mult, plen, i = 1, 0, 0
        while True:
            b = rest[i]; i += 1
            plen += (b & 0x7F) * mult
            if not (b & 0x80):
                break
            mult *= 128
        return topic, rest[i + plen:]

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
    ap.add_argument("--password", help="prefer the MQTT_PASSWORD environment variable: "
                    "an argument is visible to every user in `ps`")
    ap.add_argument("--tls", action="store_true", help="connect over TLS (verified)")
    ap.add_argument("--cafile", help="CA file for --tls, in place of the system CAs")
    ap.add_argument("--client-id", default="mqtt-min-cli")
    ap.add_argument("--topic", required=True)
    ap.add_argument("--payload", default="")
    ap.add_argument("--retain", action="store_true")
    ap.add_argument("--expect-ok", action="store_true", help="exit 1 unless acked success")
    ap.add_argument("--expect-denied", action="store_true", help="exit 1 unless refused")
    a = ap.parse_args(argv)
    if a.password is None:
        import os
        a.password = os.environ.get("MQTT_PASSWORD") or None

    try:
        with Mqtt(a.host, a.port, a.user, a.password, a.client_id,
                  tls=a.tls, cafile=a.cafile) as m:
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
