"""scan.py — the band-scan engine: retune the ONE dongle for a while, then put it back.

Safety model: time-boxed, auto-restoring, visible in Home Assistant.
  - a plan is a named preset (presets.json) — never free-form frequencies from a caller
  - SCAN_MAX_MINUTES is a hard ceiling; a longer plan is truncated
  - restore = home frequency + home sample rate + disable every decoder this scan enabled,
    then read the frequency back to confirm. Retries forever, loudly (health
    `restore_failed`), because a receiver left on 315 MHz silently kills every 433 MHz sensor
  - /data/scan-active.json marks a scan in progress; scanner.py restores on start if it
    finds one (crash + restart), and the SIGTERM handler restores before exit
  - the receiver's own CLI carries no -f/-s, so a restart of IT is a restore too
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time

from receiver import ReceiverError

log = logging.getLogger("scan")


class ScanEngine:
    def __init__(self, cfg, db, receiver, state):
        self.cfg, self.db, self.rx, self.state = cfg, db, receiver, state
        self._lock = threading.Lock()
        self._thread = None
        self._abort = threading.Event()
        self.marker = os.path.join(cfg.data_dir, "scan-active.json")
        self.current = None          # dict while a scan runs
        self.last_error = None
        self.restore_failed = False

    # --------------------------------------------------------------- presets
    def presets(self) -> list[dict]:
        try:
            with open(os.path.join(self.cfg.data_dir, "presets.json")) as f:
                return json.load(f).get("presets", [])
        except (OSError, ValueError) as e:
            log.error("presets.json unreadable: %s", e)
            return []

    def preset(self, name: str) -> dict | None:
        return next((p for p in self.presets() if p.get("name") == name), None)

    # ----------------------------------------------------------------- start
    def start(self, preset_name: str, source: str) -> tuple[bool, str]:
        """-> (accepted, reason). `source` is 'ui' or 'mqtt' for the audit log."""
        p = self.preset(preset_name)
        if p is None:
            return False, "unknown preset %r" % preset_name
        with self._lock:
            if self._thread and self._thread.is_alive():
                return False, "a scan is already running"
            if not self.rx.ok():
                return False, "receiver /cmd API not reachable"
            steps, total = [], 0.0
            for s in p.get("steps", []):
                mins = float(s.get("minutes", 5))
                if total + mins > self.cfg.scan_max_minutes:
                    mins = max(0.0, self.cfg.scan_max_minutes - total)
                if mins <= 0:
                    break
                steps.append({"freq_hz": int(s["freq_hz"]), "minutes": mins,
                              "sample_rate": s.get("sample_rate"), "protocols": s.get("protocols") or []})
                total += mins
            if not steps:
                return False, "preset has no runnable steps"
            self._abort.clear()
            self._thread = threading.Thread(target=self._run, args=(p["name"], steps), name="scan", daemon=True)
            self._thread.start()
        self.state.audit("start_scan", {"preset": preset_name, "source": source, "minutes": total})
        return True, "started %s (%d step(s), %.0f min)" % (p["name"], len(steps), total)

    def stop(self, source: str) -> tuple[bool, str]:
        if not (self._thread and self._thread.is_alive()):
            return False, "no scan running"
        self._abort.set()
        self.state.audit("stop_scan", {"source": source})
        return True, "stopping"

    def running(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    # ------------------------------------------------------------------ run
    def _run(self, name: str, steps: list[dict]):
        scan_id = self.db.scan_start(name, steps)
        self._write_marker({"scan_id": scan_id, "preset": name, "started": time.time()})
        results = {}
        status = "done"
        enabled = []
        try:
            for i, s in enumerate(steps):
                if self._abort.is_set():
                    status = "aborted"
                    break
                t0 = time.time()
                ends = t0 + s["minutes"] * 60
                self.current = {"scan_id": scan_id, "preset": name, "step": i, "steps": len(steps),
                                "freq_hz": s["freq_hz"], "ends_at": ends, "started": t0}
                try:
                    if s.get("sample_rate"):
                        self.rx.set_sample_rate(int(s["sample_rate"]))
                    for n in s["protocols"]:
                        self.rx.set_protocol(int(n), True)
                        enabled.append(int(n))
                    self.rx.set_center_frequency(s["freq_hz"])
                except ReceiverError as e:
                    log.error("step %d: %s", i, e)
                    self.last_error = str(e)
                    status = "aborted"
                    break
                # The setter is asynchronous inside rtl_433 (it takes effect when the SDR
                # stream restarts, a second or two later), so a get right after the set
                # still reports the OLD value. Publish now, then assert what we set.
                self.state.publish_now()
                self.state.set_freq(s["freq_hz"])
                while time.time() < ends and not self._abort.is_set():
                    self._abort.wait(1.0)
                t1 = time.time()
                results[str(i)] = dict(self.db.heard_between(t0, t1, s["freq_hz"]), freq_hz=s["freq_hz"],
                                       seconds=int(t1 - t0))
                self.db.scan_update(scan_id, results=results)
                if self._abort.is_set():
                    status = "aborted"
        finally:
            self.current = None
            ok = self._restore(enabled)
            if not ok:
                status = "restore_failed"
            self.db.scan_update(scan_id, status=status, results=results, ended=time.time())
            self._remove_marker()
            self.state.audit("scan_end", {"scan_id": scan_id, "status": status})
            self.state.publish_now()
            log.info("scan %d %s: %s", scan_id, name, status)

    # -------------------------------------------------------------- restore
    def restore(self, reason: str = "") -> bool:
        """Public: put the receiver back on its home settings (used at start-up and SIGTERM)."""
        log.info("restore requested%s", (" (%s)" % reason) if reason else "")
        return self._restore([])

    def _restore(self, enabled: list[int]) -> bool:
        delay = 2
        for attempt in range(1, 6):
            try:
                for n in enabled:
                    self.rx.set_protocol(n, False)
                self.rx.set_sample_rate(self.cfg.home_sample_rate)
                self.rx.set_center_frequency(self.cfg.home_freq)
                time.sleep(3)            # the setter is async: the stream restarts first
                got = self.rx.center_frequency()
                if got is None or abs(got - self.cfg.home_freq) > 1000:
                    raise ReceiverError("read back %r, wanted %d" % (got, self.cfg.home_freq))
                self.state.set_freq(self.cfg.home_freq)
                self.restore_failed = False
                return True
            except ReceiverError as e:
                log.error("restore attempt %d failed: %s", attempt, e)
                self.last_error = str(e)
                time.sleep(delay)
                delay = min(delay * 2, 30)
        self.restore_failed = True
        # Keep trying in the background forever: a receiver parked off-band is the one
        # failure this service must never go quiet about.
        threading.Thread(target=self._restore_forever, args=(enabled,), name="restore", daemon=True).start()
        return False

    def _restore_forever(self, enabled):
        while self.restore_failed:
            time.sleep(60)
            try:
                for n in enabled:
                    self.rx.set_protocol(n, False)
                self.rx.set_sample_rate(self.cfg.home_sample_rate)
                self.rx.set_center_frequency(self.cfg.home_freq)
                got = self.rx.center_frequency()
                if got is not None and abs(got - self.cfg.home_freq) <= 1000:
                    self.state.set_freq(self.cfg.home_freq)
                    self.restore_failed = False
                    log.info("restore succeeded on retry")
                    self.state.publish_now()
            except ReceiverError as e:
                log.error("restore retry: %s", e)

    # --------------------------------------------------------------- marker
    def _write_marker(self, d: dict):
        try:
            with open(self.marker, "w") as f:
                json.dump(d, f)
        except OSError as e:
            log.warning("cannot write %s: %s", self.marker, e)

    def _remove_marker(self):
        try:
            os.remove(self.marker)
        except FileNotFoundError:
            pass
        except OSError as e:
            log.warning("cannot remove %s: %s", self.marker, e)

    def stale_marker(self) -> dict | None:
        try:
            with open(self.marker) as f:
                return json.load(f)
        except (OSError, ValueError):
            return None
