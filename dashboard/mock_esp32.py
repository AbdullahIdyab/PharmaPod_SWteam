#!/usr/bin/env python3
"""
Mock ESP32 for the PharmaPod sensor dashboard.

It pretends to be the ESP32: it serves the dashboard page and streams one
processed sample per simulated second over Server-Sent Events (/events),
in exactly the format the real ESP32 should send (see README.md).

The readings come from the Control Logic subteam's own controller and
simulator (pharmapod/controller.py, pharmapod/simulator.py). This file only
adds the channels the simulator doesn't model (reservoir and fill-line
temperatures, stirrer power, energy, the E-101 trip, the power rails) and
does the "ESP32 job" of checking each value against its limits.

Run:
    python mock_esp32.py              # then open http://localhost:8000
    python mock_esp32.py --speed 20 --port 8080

Standard library only. Every value it sends is labelled SIMULATED.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import queue
import random
import threading
import time
from collections import deque
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from pharmapod import config
from pharmapod.controller import Controller, Outputs, State
from pharmapod.simulator import SCENARIOS, SimulatedPlant

HERE = os.path.dirname(os.path.abspath(__file__))

with open(os.path.join(HERE, "channels.json"), encoding="utf-8") as fh:
    CHANNELS = {c["tag"]: c for c in json.load(fh)["channels"]}

# Same wording as run_simulation.py / PharmaPod_STT.drawio.
TRANSITION_LABELS = {
    (State.IDLE, State.PRECHECK): "Start pressed",
    (State.PRECHECK, State.DOSING): "Equipment ready, readings valid",
    (State.DOSING, State.MIXING): "Dose accepted",
    (State.MIXING, State.CONDITIONING): "Mix cycle verified",
    (State.CONDITIONING, State.IN_PROCESS_QC): "Temp ready",
    (State.IN_PROCESS_QC, State.FILLING): "Required checks passed",
    (State.FILLING, State.FINAL_QC): "Dispensing stopped",
    (State.FINAL_QC, State.FILLING): "Unit accepted, cleaning done, fewer than 4 filled",
    (State.FINAL_QC, State.DOSING): "Unit accepted, cleaning done, fewer than 4 filled",
    (State.FINAL_QC, State.COMPLETE): "4 accepted, cleaning and batch QC passed",
    (State.COMPLETE, State.IDLE): "Batch closed",
    (State.FAULT_HOLD, State.RESET): "Operator requests reset and recovery checks pass",
    (State.RESET, State.IDLE): "Reset verified",
}

# Extra faults the dashboard's demo buttons can inject on top of a scenario.
INJECTIONS = ("tshh_trip", "rail_overshoot", "supply_sag", "comms_loss")

AMBIENT_C = 21.8
FAULT_HOLD_S = 40.0  # process seconds the simulated operator waits before pressing Reset
TEMP_ALARM_STATES = {
    State.DOSING, State.MIXING, State.CONDITIONING, State.IN_PROCESS_QC,
    State.FILLING, State.FINAL_QC, State.FAULT_HOLD,
}
BATCH_ACTIVE_STATES = TEMP_ALARM_STATES - {State.FAULT_HOLD}

# ASSUMPTIONS for channels the simulator doesn't model (labelled in channels.json).
STIRRER_POWER_AT_400_W = 6.0   # JI-101, scales with rpm^3
E101_CIRCULATION_W = 10.0      # jacket loop running
E101_HEAT_COOL_W = 60.0        # heater or chiller actively on


def channel_status(tag: str, value, checked: bool) -> str:
    """The ESP32's job: classify one processed value.
    NO_DATA = sensor gave nothing (never treated as a pass)
    STANDBY = valid value, but this channel isn't alarmed in the current step
    """
    if value is None:
        return "NO_DATA"
    ch = CHANNELS[tag]
    if ch.get("kind") == "trip":
        return "TRIP" if value else "OK"
    if not checked:
        return "STANDBY"
    if ch["lo"] is not None and value < ch["lo"]:
        return "LOW"
    if ch["hi"] is not None and value > ch["hi"]:
        return "HIGH"
    return "OK"


# Steps where a batch is actively running (Start is refused, Stop is allowed).
BUSY_STATES = {
    State.PRECHECK, State.DOSING, State.MIXING, State.CONDITIONING,
    State.IN_PROCESS_QC, State.FILLING, State.FINAL_QC,
}


class BusyError(Exception):
    pass


class MockESP32:
    def __init__(self, speed: float):
        self.speed = speed
        self.lock = threading.Lock()
        self.subscribers: list[queue.Queue] = []
        self.history: deque = deque(maxlen=900)
        self.seq = 0
        self.pending_scenario: str | None = None
        self.pending_start = False     # Start button pressed on the dashboard
        self.pending_stop = False      # Stop button pressed on the dashboard
        self.start_requested = False
        self.comms_paused_until = 0.0
        self.trip_until_rt = self.sag_until_rt = self.rail_start_rt = -1e9
        self.controller = None
        # Boot into IDLE and wait: a batch only starts when the dashboard asks.
        self._start("normal")

    # -- run control --------------------------------------------------

    def _start(self, scenario: str) -> None:
        self.scenario = scenario
        prev = self.controller
        self.controller = Controller()
        if prev is not None:  # keep batch IDs counting up across runs
            self.controller._batch_counter = prev._batch_counter
        self.plant = SimulatedPlant(scenario=scenario, seed=random.randrange(1_000_000))
        self.t = 0.0
        self.prev_outputs = Outputs()
        self.pending_scenario = None

        self.ti101 = AMBIENT_C + random.uniform(-0.6, 0.6)
        self.ti102 = AMBIENT_C + random.uniform(-0.6, 0.6)
        self.ti105 = AMBIENT_C
        self.vessel_g = 0.0
        self.energy_wh = 0.0
        self.dropout_until: dict[str, float] = {}
        self.fault_at: float | None = None
        self._events_seen = 0

    def request_start(self, name: str) -> None:
        if name not in SCENARIOS:
            raise ValueError(name)
        with self.lock:
            if self.controller.state in BUSY_STATES:
                raise BusyError("a batch is already running")
            self.pending_scenario = name
            self.pending_start = True

    def request_stop(self) -> None:
        with self.lock:
            if self.controller.state not in (State.IDLE, State.COMPLETE):
                self.pending_stop = True

    def inject(self, fault: str) -> None:
        if fault not in INJECTIONS:
            raise ValueError(fault)
        # Injections are timed in REAL seconds so they stay visible at any speed.
        now = time.monotonic()
        with self.lock:
            if fault == "tshh_trip":
                self.trip_until_rt = now + 6
            elif fault == "supply_sag":
                self.sag_until_rt = now + 6
            elif fault == "rail_overshoot":
                self.rail_start_rt = now
            elif fault == "comms_loss":
                self.comms_paused_until = now + 8

    def set_speed(self, speed: float) -> None:
        with self.lock:
            self.speed = max(0.5, min(100.0, speed))

    # -- simulation ---------------------------------------------------

    def tick(self) -> dict:
        with self.lock:
            stopped = None
            if self.pending_stop:
                # Operator abort: drop the batch and go back to IDLE.
                old = self.controller
                stopped = {"from": old.state.value, "to": State.IDLE.value, "reason": "Stopped by operator"}
                batch_id = old.batch.batch_id if old.batch else None
                self.pending_stop = False
                self._start(self.scenario)
            if self.pending_scenario:
                self._start(self.pending_scenario)
                self.start_requested = self.pending_start
                self.pending_start = False
            msg = self._tick_locked()
            if stopped:
                msg["transition"] = stopped
                msg["stopped_batch"] = batch_id
            return msg

    def _tick_locked(self) -> dict:
        c, p, t = self.controller, self.plant, self.t
        state = c.state
        batch_before = c.batch
        doses_before = len(batch_before.feed_doses) if batch_before else 0

        r = p.step(self.prev_outputs, state, t)
        # Only the dashboard's Start button starts a batch (the simulator
        # would otherwise press Start by itself as soon as it is IDLE).
        if state == State.IDLE:
            r.start_pressed = self.start_requested
            self.start_requested = False
        tripped = time.monotonic() < self.trip_until_rt
        if tripped:
            r.equipment_trip = True
        # The simulator's operator presses Reset 3 s after a fault, which is a
        # blink at demo speed. Hold the fault for FAULT_HOLD_S process seconds
        # (and while a trip is still active) so the fault can be seen.
        if state == State.FAULT_HOLD:
            if self.fault_at is None:
                self.fault_at = t
            ready = (t - self.fault_at) >= FAULT_HOLD_S and not tripped
            r.reset_pressed = ready
            r.reset_recovery_ok = ready
        else:
            self.fault_at = None
        outputs = c.scan(r)

        transition = None
        if c.state != state:
            reason = (c._fault_reason or "Fault") if c.state == State.FAULT_HOLD else TRANSITION_LABELS.get((state, c.state), "")
            transition = {"from": state.value, "to": c.state.value, "reason": reason}

        events = []
        if c.batch is not None:
            new =c.batch.events[self._events_seen:] if c.batch is batch_before else c.batch.events
            events = [dict(e) for e in new]
            self._events_seen = len(c.batch.events)
        else:
            self._events_seen = 0

        channels = self._channels(state, r, outputs, doses_before)

        self.prev_outputs = outputs
        self.t += 1.0
        self.seq += 1

        b = c.batch
        batch = None
        if b is not None:
            batch = {
                "id": b.batch_id,
                "feeds": b.feed_doses,
                "fills": [
                    {**f, "mass_g": round(f["volume_ml"] * config.MIX_DENSITY_G_PER_ML, 2)} for f in b.fills
                ],
                "checks": b.checks,
                "tracer_cv_percent": b.tracer_cv_percent,
                "total_accepted_guarded_ml": b.total_accepted_guarded_ml,
                "final_result": b.final_result,
            }

        return {
            "type": "sample",
            "seq": self.seq,
            "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            "t_s": t,
            "source": config.DATA_SOURCE_LABEL,
            "scenario": self.scenario,
            "state": state.value,
            "fault_reason": c._fault_reason if state in (State.FAULT_HOLD, State.RESET) else None,
            "fill_unit": c._unit_index if state in (State.FILLING, State.FINAL_QC) else None,
            "fills_done": c._total_filled if b is not None else 0,
            "fill_target": config.FILL_COUNT,
            "transition": transition,
            "events": events,
            "batch": batch,
            "channels": channels,
        }

    def _channels(self, state: State, r, outputs: Outputs, doses_before: int) -> dict:
        c, p, t = self.controller, self.plant, self.t
        g = random.gauss

        # The plant only moves temperature/mixer in some states; relax them otherwise.
        if state in (State.IDLE, State.PRECHECK, State.COMPLETE, State.FAULT_HOLD, State.RESET):
            p.temp_c += (AMBIENT_C - p.temp_c) * 0.05
        if state != State.MIXING:
            p.mixer_rpm = max(0.0, p.mixer_rpm - 80.0)

        # TT-101 vessel temperature
        tt101 = r.temp_c if r.temp_c is not None else p.temp_c + g(0, 0.1)

        # SIC-101 stirrer speed (a dropout keeps the sensor dead for a few seconds)
        if state == State.MIXING and r.mixer_rpm is None:
            self.dropout_until["SIC-101"] = t + 6
        if t < self.dropout_until.get("SIC-101", -1):
            sic101 = None
        elif state == State.MIXING and r.mixer_rpm is not None:
            sic101 = max(0.0, r.mixer_rpm)
        else:
            sic101 = p.mixer_rpm + (g(0, 2.0) if p.mixer_rpm > 1 else 0.0)
        sic_checked = state == State.MIXING and p._mixing_ticks_at_speed > 0 and outputs.mixer_on

        # WI-101 vessel mass: accepted doses + current feed - QC samples - fills
        b = c.batch
        dens = config.MIX_DENSITY_G_PER_ML
        if b is not None and state not in (State.IDLE, State.PRECHECK):
            m = sum(d["actual_mass_g"] for d in b.feed_doses[:doses_before])
            if state == State.DOSING and r.dose_mass_g is not None:
                m += r.dose_mass_g
            if b.checks.get("tracer_cv") == "PASS":
                m -= config.QC_SAMPLE_MASS_G
            m -= sum(f["volume_ml"] for f in b.fills) * dens
            if state == State.FILLING and r.fill_volume_ml is not None:
                m -= r.fill_volume_ml * dens
            self.vessel_g = max(0.0, m)
        else:
            self.vessel_g = max(0.0, self.vessel_g - 40.0)  # drained / rinsed after the batch
        wi101 = max(0.0, self.vessel_g + g(0, 0.15))

        # WI-105 filling scale
        wi105_checked = False
        if state == State.FILLING and r.fill_volume_ml is not None:
            wi105 = max(0.0, r.fill_volume_ml) * dens
        elif state == State.FINAL_QC and c._last_fill_volume is not None and not (r.cleaning_done or False):
            wi105 = c._last_fill_volume * dens + g(0, 0.05)
            wi105_checked = True
        elif state == State.FAULT_HOLD and b is not None and b.checks.get("fill_volumes") == "FAIL" and c._last_fill_volume:
            wi105 = c._last_fill_volume * dens + g(0, 0.05)  # rejected bottle still on the scale
            wi105_checked = True
        else:
            wi105 = abs(g(0, 0.03))

        # Temperatures not in the simulator
        self.ti101 += (AMBIENT_C - self.ti101) * 0.01 + g(0, 0.02)
        self.ti102 += (AMBIENT_C - self.ti102) * 0.01 + g(0, 0.02)
        target_105 = tt101 - 0.3 if state in (State.FILLING, State.FINAL_QC) else AMBIENT_C
        self.ti105 += (target_105 - self.ti105) * 0.3 + g(0, 0.03)

        # Stirrer power and batch energy
        rpm = sic101 if sic101 is not None else p.mixer_rpm
        ji101 = STIRRER_POWER_AT_400_W * (rpm / 400.0) ** 3 + 0.4 if rpm > 5 else 0.0
        if state == State.PRECHECK:
            self.energy_wh = 0.0
        e101_w = 0.0
        if state in BATCH_ACTIVE_STATES:
            e101_w = E101_HEAT_COOL_W if (outputs.heater_on or outputs.cooler_on) else E101_CIRCULATION_W
        self.energy_wh += (ji101 + e101_w) / 3600.0

        # Power rails (Buck converter report). The overshoot starts at the REV2
        # PSpice peak (5.63 V) and decays; the real event lasts ~1.8 ms, it is
        # stretched to a few seconds here only so it can be seen at 1 Hz.
        now = time.monotonic()
        v24 = (17.2 if now < self.sag_until_rt else 24.0) + g(0, 0.03)
        since = now - self.rail_start_rt
        v5 = 5.01 + g(0, 0.006)
        if 0 <= since < 10:
            v5 += 0.62 * math.exp(-since / 2.5)

        tshh = 1 if now < self.trip_until_rt else 0

        values = {
            "TT-101": (tt101, state in TEMP_ALARM_STATES),
            "SIC-101": (sic101, sic_checked),
            "WI-101": (wi101, True),
            "WI-105": (wi105, wi105_checked),
            "TI-105": (self.ti105, state == State.FILLING),
            "TI-101": (self.ti101, True),
            "TI-102": (self.ti102, True),
            "JI-101": (ji101, False),
            "JQ-101": (self.energy_wh, state not in (State.IDLE,)),
            "TSHH-101": (tshh, True),
            "EI-24V": (v24, True),
            "EI-5V": (v5, True),
        }
        out = {}
        for tag, (v, checked) in values.items():
            dec = CHANNELS[tag]["decimals"]
            out[tag] = {"v": None if v is None else round(v, dec + 1), "st": channel_status(tag, v, checked)}
        return out

    # -- streaming ----------------------------------------------------

    def subscribe(self) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=2000)
        with self.lock:
            for msg in self.history:
                q.put_nowait(msg)
            self.subscribers.append(q)
        return q

    def unsubscribe(self, q: queue.Queue) -> None:
        with self.lock:
            if q in self.subscribers:
                self.subscribers.remove(q)

    def run_forever(self) -> None:
        while True:
            msg = json.dumps(self.tick(), ensure_ascii=False)
            if time.monotonic() >= self.comms_paused_until:
                with self.lock:
                    self.history.append(msg)
                    for q in list(self.subscribers):
                        try:
                            q.put_nowait(msg)
                        except queue.Full:
                            pass
            time.sleep(1.0 / self.speed)

    def info(self) -> dict:
        return {
            "device": "mock-esp32",
            "demo": True,
            "scenario": self.scenario,
            "state": self.controller.state.value,
            "scenarios": list(SCENARIOS),
            "injections": list(INJECTIONS),
            "speed": self.speed,
        }


# Only these files are served, so nothing else in the folder is exposed.
STATIC_FILES = {
    "/index.html": "text/html; charset=utf-8",
    "/style.css": "text/css; charset=utf-8",
    "/xlsx.js": "text/javascript; charset=utf-8",
    "/app.js": "text/javascript; charset=utf-8",
    "/channels.json": "application/json; charset=utf-8",
}


def make_handler(esp: MockESP32):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):  # keep the console readable
            pass

        def _send(self, code: int, body: bytes, ctype: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, obj, code: int = 200) -> None:
            self._send(code, json.dumps(obj).encode(), "application/json")

        def do_GET(self):
            path = self.path.split("?")[0]
            if path == "/":
                path = "/index.html"
            if path in STATIC_FILES:
                with open(os.path.join(HERE, path[1:]), "rb") as fh:
                    self._send(200, fh.read(), STATIC_FILES[path])
            elif path == "/api/info":
                self._json(esp.info())
            elif path == "/events":
                self._stream()
            else:
                self._send(404, b"not found", "text/plain")

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            try:
                body = json.loads(self.rfile.read(length) or b"{}")
                if self.path == "/api/start":
                    esp.request_start(body["name"])
                elif self.path == "/api/stop":
                    esp.request_stop()
                elif self.path == "/api/inject":
                    esp.inject(body["fault"])
                elif self.path == "/api/speed":
                    esp.set_speed(float(body["speed"]))
                else:
                    return self._send(404, b"not found", "text/plain")
            except BusyError as exc:
                return self._json({"ok": False, "error": str(exc)}, 409)
            except (ValueError, KeyError, TypeError) as exc:
                return self._json({"ok": False, "error": str(exc)}, 400)
            self._json({"ok": True, **esp.info()})

        def _stream(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            q = esp.subscribe()
            try:
                self.wfile.write(b"retry: 2000\n\n")
                while True:
                    try:
                        msg = q.get(timeout=10)
                        self.wfile.write(f"data: {msg}\n\n".encode("utf-8"))
                    except queue.Empty:
                        self.wfile.write(b": keepalive\n\n")
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass
            finally:
                esp.unsubscribe(q)

    return Handler


def main() -> None:
    ap = argparse.ArgumentParser(description="Mock ESP32 for the PharmaPod dashboard")
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--speed", type=float, default=10.0, help="simulated seconds per real second (default 10)")
    args = ap.parse_args()

    esp = MockESP32(speed=args.speed)
    threading.Thread(target=esp.run_forever, daemon=True).start()

    server = ThreadingHTTPServer(("0.0.0.0", args.port), make_handler(esp))
    server.daemon_threads = True
    print(f"Mock ESP32 running. Open http://localhost:{args.port} in a browser (Ctrl+C to stop).")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")


if __name__ == "__main__":
    main()
