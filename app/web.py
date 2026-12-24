"""web.py — the HTTP surface: the page, and the JSON API the page and the container
healthcheck read. stdlib ThreadingHTTPServer; no framework.

Routes
  GET  /                         device table (ui.PAGE)
  GET  /device/<key>             device detail
  GET  /scan                     scan control + history
  GET  /api/state                healthcheck target: receiver_ok, mqtt_ok, freq, counts
  GET  /api/devices?since=SECS&sort=last_seen|packets|first_seen|model
  GET  /api/device/<key>
  POST /api/device/<key>         {"label":..,"note":..,"adopted":bool}
  GET  /api/scan                 current + history + presets
  POST /api/scan                 {"preset": name}   -> start
  DELETE /api/scan               stop
  GET  /api/receiver             read-only getters from rtl_433 (settings, protocols, gain)
"""
from __future__ import annotations

import json
import logging
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import tls_serve
import ui
from receiver import ReceiverError

log = logging.getLogger("web")


def serve(cfg, db, state, scan):
    class H(BaseHTTPRequestHandler):
        server_version = "rtl433-scanner"

        def log_message(self, format, *args):   # quiet: one line per request is noise on a Pi
            pass

        # ---------------------------------------------------------- helpers
        def _send(self, code, body, ctype="application/json; charset=utf-8"):
            if isinstance(body, (dict, list)):
                body = json.dumps(body, default=str)
            data = body.encode("utf-8") if isinstance(body, str) else body
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def _html(self, body):
            self._send(200, body, "text/html; charset=utf-8")

        def _body(self):
            n = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(n) if n else b""
            try:
                d = json.loads(raw.decode("utf-8")) if raw else {}
            except ValueError:
                d = {}
            return d if isinstance(d, dict) else {}

        # -------------------------------------------------------------- GET
        def do_GET(self):
            u = urllib.parse.urlsplit(self.path)
            q = urllib.parse.parse_qs(u.query)
            p = u.path
            try:
                if p == "/":
                    return self._html(ui.page_devices(cfg))
                if p.startswith("/device/"):
                    return self._html(ui.page_device(cfg, urllib.parse.unquote(p[len("/device/"):])))
                if p == "/scan":
                    return self._html(ui.page_scan(cfg))
                if p == "/api/state":
                    return self._send(200, state.api_state())
                if p == "/api/devices":
                    since = q.get("since", [""])[0]
                    since_ts = (time.time() - float(since)) if since else None
                    return self._send(200, {"devices": db.devices(since_ts, q.get("sort", ["last_seen"])[0]),
                                            "now": time.time(), "freq_hz": state.current_freq_hz()})
                if p.startswith("/api/device/"):
                    d = db.device(urllib.parse.unquote(p[len("/api/device/"):]))
                    return self._send(200 if d else 404, d or {"error": "unknown device"})
                if p == "/api/scan":
                    return self._send(200, {"current": scan.current, "running": scan.running(),
                                            "restore_failed": scan.restore_failed, "last_error": scan.last_error,
                                            "presets": scan.presets(), "history": db.scans(),
                                            "max_minutes": cfg.scan_max_minutes, "home_freq_hz": cfg.home_freq,
                                            "freq_hz": state.current_freq_hz(), "now": time.time()})
                if p == "/api/receiver":
                    out = {}
                    for name, fn in (("center_frequency", state.rx.center_frequency),
                                     ("sample_rate", state.rx.sample_rate), ("gain", state.rx.gain),
                                     ("stats", state.rx.stats), ("protocols", state.rx.protocols)):
                        try:
                            out[name] = fn()
                        except ReceiverError as e:
                            out[name] = {"error": str(e)}
                    return self._send(200, out)
                if p == "/api/audit":
                    return self._send(200, {"audit": _tail(cfg.data_dir + "/audit.jsonl", 200)})
                return self._send(404, {"error": "not found"})
            except Exception as e:          # a handler bug must not take the server down
                log.exception("GET %s", p)
                return self._send(500, {"error": str(e)})

        # ------------------------------------------------------------- POST
        def do_POST(self):
            p = urllib.parse.urlsplit(self.path).path
            d = self._body()
            try:
                if p.startswith("/api/device/"):
                    key = urllib.parse.unquote(p[len("/api/device/"):])
                    if not db.device(key):
                        return self._send(404, {"error": "unknown device"})
                    db.set_label(key, d.get("label"), d.get("note"), d.get("adopted"))
                    state.audit("label", {"key": key, "label": d.get("label"), "adopted": d.get("adopted")})
                    return self._send(200, db.device(key))
                if p == "/api/scan":
                    ok, why = scan.start(str(d.get("preset", "")), "ui")
                    state.publish_now()
                    return self._send(200 if ok else 409, {"accepted": ok, "reason": why})
                return self._send(404, {"error": "not found"})
            except Exception as e:
                log.exception("POST %s", p)
                return self._send(500, {"error": str(e)})

        def do_DELETE(self):
            p = urllib.parse.urlsplit(self.path).path
            if p == "/api/scan":
                ok, why = scan.stop("ui")
                return self._send(200 if ok else 409, {"accepted": ok, "reason": why})
            return self._send(404, {"error": "not found"})

    # Extra listeners -- HTTPS from a certificate mounted at /certs, and plain :80 for a
    # bare-hostname URL -- when WEB_HTTPS_PORT / WEB_HTTP_ALT_PORT are set. Fail-soft, and cfg.port stays canonical: the healthcheck reads it.
    tls_serve.start_extra(H, log=log.info)
    srv = ThreadingHTTPServer(("0.0.0.0", cfg.port), H)
    srv.daemon_threads = True
    srv.serve_forever()


def _tail(path, n):
    try:
        with open(path) as f:
            lines = f.readlines()[-n:]
        return [json.loads(x) for x in lines if x.strip()]
    except (OSError, ValueError):
        return []
