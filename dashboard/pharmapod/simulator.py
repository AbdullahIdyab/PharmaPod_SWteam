"""
A closed-loop fake plant for exercising pharmapod.controller.Controller.

The Controller never imports this module or knows it exists -- it only ever
sees Readings/Outputs. This file is the only place that would need
replacing with a real I/O adapter to drive actual hardware.

SCENARIOS (selected with --scenario on run_simulation.py):
  normal          everything nominal; completes all 4 fills -> COMPLETE -> IDLE
  dose_error      first feed overdoses by 10% -> DOSING hold -> FAULT_HOLD -> RESET -> IDLE
  temp_excursion  temperature spikes out of band during MIXING -> FAULT_HOLD -> RESET -> IDLE
  sensor_failure  mixer speed sensor reading drops out during MIXING -> FAULT_HOLD -> RESET -> IDLE
  missing_qc      in-process QC results never get entered -> timeout -> FAULT_HOLD -> RESET -> IDLE
  bad_fill        the second fill comes out under tolerance -> FINAL_QC hold -> FAULT_HOLD -> RESET -> IDLE

Every reading produced here is simulated -- there is no real hardware yet --
which is why run_simulation.py labels every logged row data_source=SIMULATED.
"""

from __future__ import annotations

import random
from typing import Optional

from . import config
from .controller import Outputs, Readings, State

SCENARIOS = ("normal", "dose_error", "temp_excursion", "sensor_failure", "missing_qc", "bad_fill")


class SimulatedPlant:
    def __init__(self, scenario: str = "normal", seed: int = 0):
        if scenario not in SCENARIOS:
            raise ValueError(f"Unknown scenario {scenario!r}; choose from {SCENARIOS}")
        self.scenario = scenario
        self.rng = random.Random(seed)

        self.temp_c = 22.0
        self.mixer_rpm = 0.0

        self._active_feed_name: Optional[str] = None
        self._feed_actual_target_g = 0.0
        self._feed_mass_g = 0.0
        self._feed_rate_g_s = 0.0
        self._feed_dosing_stopped = False
        self._dose_error_done = False

        self._mixing_ticks_at_speed = 0
        self._sensor_failure_done = False

        self._temp_excursion_done = False

        self._qc_entry_armed_at: Optional[float] = None
        self._qc_values_released = False

        self._fill_volume_ml = 0.0
        self._fill_stopped = False
        self._bad_fill_done = False

        self._cleaning_started_at: Optional[float] = None

        self._prev_state: Optional[State] = None
        self._start_sent = False
        self._fault_entered_at: Optional[float] = None
        self._reset_sent = False
        self._complete_entered_at: Optional[float] = None
        self._close_sent = False

    # ------------------------------------------------------------------

    def step(self, outputs: Outputs, state: State, time_s: float) -> Readings:
        r = Readings(time_s=time_s)
        r.equipment_trip = False
        r.equipment_ready = True
        r.recipe_valid = True

        if state != self._prev_state:
            if state == State.FAULT_HOLD:
                self._fault_entered_at = time_s
                self._reset_sent = False
            if state == State.COMPLETE:
                self._complete_entered_at = time_s
                self._close_sent = False
            if state == State.IN_PROCESS_QC:
                self._qc_entry_armed_at = time_s
                self._qc_values_released = False
            if state == State.FILLING:
                self._fill_volume_ml = 0.0
                self._fill_stopped = False
                fill_target = config.FILL_TARGET_ML
                if self.scenario == "bad_fill" and self._current_unit_is_second() and not self._bad_fill_done:
                    fill_target = 90.0  # below the 95-105 mL tolerance
                    self._bad_fill_done = True
                self._active_fill_target_ml = fill_target
            if state == State.FINAL_QC:
                pass
        self._prev_state = state

        if state == State.IDLE:
            if not self._start_sent:
                r.start_pressed = True
                self._start_sent = True

        elif state == State.PRECHECK:
            pass

        elif state == State.DOSING:
            self._step_temperature(outputs, r)
            self._step_dosing(outputs, r)

        elif state == State.MIXING:
            self._step_mixing(outputs, r, time_s)

        elif state == State.CONDITIONING:
            self._step_temperature(outputs, r)

        elif state == State.IN_PROCESS_QC:
            self._step_temperature(outputs, r)
            self._step_in_process_qc(r, time_s)

        elif state == State.FILLING:
            self._step_temperature(outputs, r)
            self._step_filling(outputs, r)

        elif state == State.FINAL_QC:
            self._step_temperature(outputs, r)
            r.fill_volume_ml = self._fill_volume_ml
            r.cleaning_done = self._step_cleaning(outputs, time_s)

        elif state == State.COMPLETE:
            if not self._close_sent and (time_s - self._complete_entered_at) >= 2:
                r.close_batch_pressed = True
                self._close_sent = True

        elif state == State.FAULT_HOLD:
            if not self._reset_sent and (time_s - self._fault_entered_at) >= 3:
                r.reset_pressed = True
                r.reset_recovery_ok = True
                self._reset_sent = True

        elif state == State.RESET:
            r.reset_recovery_ok = True

        return r

    # ------------------------------------------------------------------

    def _noise(self, sigma: float) -> float:
        return self.rng.gauss(0.0, sigma)

    def _step_dosing(self, outputs: Outputs, r: Readings) -> None:
        requested = outputs.pump_feed
        if requested is not None and requested != self._active_feed_name:
            spec = next(f for f in config.RECIPE if f.name == requested)
            target = spec.target_mass_g
            if self.scenario == "dose_error" and requested == "water" and not self._dose_error_done:
                target = spec.target_mass_g * 1.10  # 10% over -> fails the 5% check
                self._dose_error_done = True
            self._active_feed_name = requested
            self._feed_actual_target_g = target
            self._feed_mass_g = 0.0
            self._feed_rate_g_s = target / 15.0  # dose over ~15 simulated seconds
            self._feed_dosing_stopped = False

        if requested is not None and not self._feed_dosing_stopped:
            self._feed_mass_g += self._feed_rate_g_s
            if self._feed_mass_g >= self._feed_actual_target_g:
                self._feed_mass_g = self._feed_actual_target_g
                self._feed_dosing_stopped = True

        # Noise scales with feed size (no fixed floor) so the tiny
        # manual-addition feeds (xanthan, dye) don't randomly trip the 5%
        # check the way a fixed-magnitude sensor noise floor would.
        noise_sigma = 0.0015 * self._feed_actual_target_g
        r.dose_mass_g = max(0.0, self._feed_mass_g + self._noise(noise_sigma))
        r.dosing_stopped = self._feed_dosing_stopped

    def _step_mixing(self, outputs: Outputs, r: Readings, time_s: float) -> None:
        target = outputs.mixer_speed_rpm if outputs.mixer_on else 0.0
        if self.mixer_rpm < target:
            self.mixer_rpm = min(target, self.mixer_rpm + 60.0)
        at_speed = outputs.mixer_on and abs(self.mixer_rpm - target) <= 0.02 * target
        if at_speed:
            self._mixing_ticks_at_speed += 1

        self._step_temperature(outputs, r)

        r.mixer_at_speed = at_speed
        r.mixer_rpm = self.mixer_rpm + self._noise(2.0)

        if self.scenario == "sensor_failure" and not self._sensor_failure_done and self._mixing_ticks_at_speed > 20:
            r.mixer_rpm = None
            self._sensor_failure_done = True

    def _step_temperature(self, outputs: Outputs, r: Readings) -> None:
        if outputs.heater_on:
            self.temp_c += 0.3
        elif outputs.cooler_on:
            self.temp_c -= 0.3
        else:
            self.temp_c += (config.CONDITIONING_TARGET_C - self.temp_c) * 0.05

        if self.scenario == "temp_excursion" and not self._temp_excursion_done and self.mixer_rpm >= config.MIXING_SPEED_TARGET_RPM:
            self.temp_c = 28.0
            self._temp_excursion_done = True

        r.temp_c = self.temp_c + self._noise(0.1)

    def _step_in_process_qc(self, r: Readings, time_s: float) -> None:
        if self.scenario == "missing_qc":
            return  # operator never enters a result -> deadline timeout demonstrates the fault

        if not self._qc_values_released and (time_s - self._qc_entry_armed_at) >= 5:
            self._qc_values_released = True

        if self._qc_values_released:
            r.tracer_cv_percent = 3.0 + self._noise(0.3)
            r.xanthan_visual_ok = True

    def _step_filling(self, outputs: Outputs, r: Readings) -> None:
        fill_target = getattr(self, "_active_fill_target_ml", config.FILL_TARGET_ML)

        if outputs.fill_pump_on and not self._fill_stopped:
            self._fill_volume_ml += fill_target / 10.0  # fill over ~10 simulated seconds
            if self._fill_volume_ml >= fill_target:
                self._fill_volume_ml = fill_target
                self._fill_stopped = True

        r.fill_volume_ml = self._fill_volume_ml + self._noise(0.3)
        r.fill_stopped = self._fill_stopped

    def _current_unit_is_second(self) -> bool:
        # The "bad_fill" scenario targets the second unit specifically; this
        # is tracked by counting how many times filling has restarted.
        self._unit_restart_count = getattr(self, "_unit_restart_count", 0)
        return self._unit_restart_count == 1

    def _step_cleaning(self, outputs: Outputs, time_s: float) -> bool:
        if outputs.cleaning_on:
            if self._cleaning_started_at is None:
                self._cleaning_started_at = time_s
            done = (time_s - self._cleaning_started_at) >= 5
            if done:
                self._cleaning_started_at = None
                self._unit_restart_count = getattr(self, "_unit_restart_count", 0) + 1
                self._fill_volume_ml = 0.0
                self._fill_stopped = False
            return done
        self._cleaning_started_at = None
        return False
