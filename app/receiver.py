"""receiver.py — a thin client for rtl_433's own HTTP command API (`-F http`, :8433).

Upstream's surface (src/http_server.c): `GET /cmd?cmd=<name>[&val=<n>|&arg=<s>]` and the
JSON-RPC twin at /jsonrpc. Setters take effect on the RUNNING receiver — no restart —
and are NOT persisted: a restart of the receiver is itself a return to its CLI
defaults (433.92 MHz, 250 ksps). That fact is what makes the scan engine's restore path
safe to lean on.

Responses are JSON; the exact shape differs by command, so value extraction is tolerant:
a bare number, {"val": n}, {"result": n}, {"<cmd without get_>": n} are all accepted.
"""
from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request


class ReceiverError(RuntimeError):
    pass


class Receiver:
    def __init__(self, base_url: str, timeout: float = 6.0):
        self.base = base_url.rstrip("/")
        self.timeout = timeout

    # ------------------------------------------------------------------ raw
    def cmd(self, name: str, val=None, arg=None):
        q = {"cmd": name}
        if val is not None:
            q["val"] = str(val)
        if arg is not None:
            q["arg"] = str(arg)
        url = "%s/cmd?%s" % (self.base, urllib.parse.urlencode(q))
        try:
            with urllib.request.urlopen(url, timeout=self.timeout) as r:
                body = r.read().decode("utf-8", "replace")
        except (urllib.error.URLError, OSError, TimeoutError) as e:
            raise ReceiverError("%s: %s" % (name, e)) from e
        body = body.strip()
        if not body:
            return None
        try:
            return json.loads(body)
        except ValueError:
            return body

    @staticmethod
    def _num(resp, *keys):
        if isinstance(resp, (int, float)):
            return resp
        if isinstance(resp, str):
            try:
                return float(resp) if "." in resp else int(resp)
            except ValueError:
                return None
        if isinstance(resp, dict):
            for k in keys + ("val", "value", "result"):
                v = resp.get(k)
                if isinstance(v, (int, float)):
                    return v
                if isinstance(v, str):
                    try:
                        return float(v) if "." in v else int(v)
                    except ValueError:
                        pass
            # {"cmd":..., "val":...} nested forms
            for v in resp.values():
                if isinstance(v, dict):
                    n = Receiver._num(v, *keys)
                    if n is not None:
                        return n
        return None

    # -------------------------------------------------------------- getters
    def center_frequency(self) -> int | None:
        n = self._num(self.cmd("get_center_frequency"), "center_frequency", "frequency")
        return int(n) if n is not None else None

    def sample_rate(self) -> int | None:
        n = self._num(self.cmd("get_sample_rate"), "sample_rate")
        return int(n) if n is not None else None

    def gain(self):
        return self.cmd("get_gain")

    def stats(self):
        # rtl_433 25.12 returns {"result": "<json string>"}; unwrap it
        r = self.cmd("get_stats")
        if isinstance(r, dict) and isinstance(r.get("result"), str):
            try:
                return json.loads(r["result"])
            except ValueError:
                return r
        return r

    def protocols(self):
        # `settings` / `enabled_protocols` are "Unknown method" on 25.12; this one exists
        return self.cmd("get_protocols")

    def device_info(self):
        return self.cmd("get_dev_info")

    # -------------------------------------------------------------- setters
    def set_center_frequency(self, hz: int):
        return self.cmd("center_frequency", val=int(hz))

    def set_sample_rate(self, sps: int):
        return self.cmd("sample_rate", val=int(sps))

    def set_protocol(self, number: int, enable: bool = True):
        # rtl_433 CLI semantics: "-R n" enables, "-R -n" disables.
        return self.cmd("protocol", val=int(number) if enable else -int(number))

    def ok(self) -> bool:
        try:
            return self.center_frequency() is not None
        except ReceiverError:
            return False
