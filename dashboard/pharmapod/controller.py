"""
PharmaPod control logic.

This module knows nothing about the simulator, the CSV log or the JSON batch
file. Each scan it is handed a Readings snapshot and returns an Outputs
command snapshot -- that is the whole interface, so a real I/O adapter could
sit where pharmapod/simulator.py sits today without this file changing.

The state machine follows Ripon's pseudocode (PharmaPod_STT.drawio) with the
amendments agreed in CLAUDE.md: IN_PROCESS_QC is used instead of CURRENT_QC,
and the FINAL_QC fill loop is a config switch (pharmapod.config.FILL_LOOP_RETURN_STATE).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Dict, List, Optional

from . import config


class State(str, Enum):
    IDLE = "IDLE"
    PRECHECK = "PRECHECK"
    DOSING = "DOSING"
    MIXING = "MIXING"
    CONDITIONING = "CONDITIONING"
    IN_PROCESS_QC = "IN_PROCESS_QC"
    FILLING = "FILLING"
    FINAL_QC = "FINAL_QC"
    COMPLETE = "COMPLETE"
    FAULT_HOLD = "FAULT_HOLD"
    RESET = "RESET"


# States in which a trip, a missing required sensor, a blown deadline or a
# temperature excursion all trip the shared fault rule -> FAULT_HOLD.
ACTIVE_PROCESS_STATES = {
    State.PRECHECK,
    State.DOSING,
    State.MIXING,
    State.CONDITIONING,
    State.IN_PROCESS_QC,
    State.FILLING,
    State.FINAL_QC,
}

# Design basis: temperature must be 21-25 C "from first dosing until filling
# complete" -- i.e. everything from DOSING through FINAL_QC.
TEMP_MONITORED_STATES = {
    State.DOSING,
    State.MIXING,
    State.CONDITIONING,
    State.IN_PROCESS_QC,
    State.FILLING,
    State.FINAL_QC,
}

# States with their own deadline but no trip/sensor checks of their own.
DEADLINE_ONLY_STATES = {State.RESET}

SIX_CHECK_KEYS = (
    "dose_accuracy",
    "temperature_band",
    "tracer_cv",
    "xanthan_visual",
    "fill_volumes",
    "total_accepted_output",
)

NOT_EVALUATED = "NOT_EVALUATED"
PASS = "PASS"
FAIL = "FAIL"


@dataclass
class Readings:
    """One scan's worth of simulated/real inputs. Any field the current
    state doesn't need may be left at its default (None/False)."""

    time_s: float

    # Operator panel
    start_pressed: bool = False
    reset_pressed: bool = False
    close_batch_pressed: bool = False

    # General equipment feedback
    equipment_trip: bool = False
    equipment_ready: Optional[bool] = None
    recipe_valid: Optional[bool] = None

    # Dosing
    dose_mass_g: Optional[float] = None
    dosing_stopped: Optional[bool] = None

    # Process-wide
    temp_c: Optional[float] = None

    # Mixing
    mixer_rpm: Optional[float] = None
    mixer_at_speed: bool = False

    # In-process QC (manual/instrument results; None == not entered yet)
    tracer_cv_percent: Optional[float] = None
    xanthan_visual_ok: Optional[bool] = None

    # Filling
    fill_volume_ml: Optional[float] = None
    fill_stopped: Optional[bool] = None

    # Cleaning between units
    cleaning_done: Optional[bool] = None

    # Fault recovery
    reset_recovery_ok: Optional[bool] = None


@dataclass
class Outputs:
    """Equipment commands for this scan. Every field defaults to the safe
    OFF state -- the controller only ever turns something ON explicitly."""

    pump_feed: Optional[str] = None  # name of the feed pump to run, else OFF
    mixer_on: bool = False
    mixer_speed_rpm: float = 0.0
    heater_on: bool = False
    cooler_on: bool = False
    fill_pump_on: bool = False
    cleaning_on: bool = False


@dataclass
class BatchRecord:
    batch_id: str
    started_at_s: float
    recipe_snapshot: List[dict] = field(default_factory=list)
    feed_doses: List[dict] = field(default_factory=list)
    fills: List[dict] = field(default_factory=list)
    checks: Dict[str, str] = field(default_factory=lambda: {k: NOT_EVALUATED for k in SIX_CHECK_KEYS})
    tracer_cv_percent: Optional[float] = None
    total_accepted_guarded_ml: Optional[float] = None
    total_dosed_mass_g: Optional[float] = None
    prep_mass_deviation_flagged: bool = False
    events: List[dict] = field(default_factory=list)
    final_result: Optional[str] = None
    final_result_time_s: Optional[float] = None

    def log_event(self, time_s: float, kind: str, message: str) -> None:
        self.events.append({"time_s": time_s, "type": kind, "message": message})

    def record_feed_dose(self, name: str, target_g: float, actual_g: float, error_fraction: float, passed: bool) -> None:
        self.feed_doses.append(
            {
                "feed": name,
                "target_mass_g": target_g,
                "actual_mass_g": actual_g,
                "error_fraction": error_fraction,
                "passed": passed,
            }
        )

    def record_fill(self, unit: int, volume_ml: float, passed: bool) -> None:
        self.fills.append({"unit": unit, "volume_ml": volume_ml, "passed": passed})

    def to_dict(self) -> dict:
        return {
            "batch_id": self.batch_id,
            "started_at_s": self.started_at_s,
            "recipe_snapshot": self.recipe_snapshot,
            "feed_doses": self.feed_doses,
            "fills": self.fills,
            "checks": self.checks,
            "tracer_cv_percent": self.tracer_cv_percent,
            "total_accepted_guarded_ml": self.total_accepted_guarded_ml,
            "total_dosed_mass_g": self.total_dosed_mass_g,
            "prep_mass_deviation_flagged": self.prep_mass_deviation_flagged,
            "events": self.events,
            "final_result": self.final_result,
            "final_result_time_s": self.final_result_time_s,
        }


class Controller:
    def __init__(self, recipe=None, fill_loop_return_state: Optional[str] = None):
        self.recipe = recipe if recipe is not None else config.RECIPE
        loop = fill_loop_return_state or config.FILL_LOOP_RETURN_STATE
        self.fill_loop_return_state = State.DOSING if loop == "DOSING" else State.FILLING

        self.state: State = State.IDLE
        self.batch: Optional[BatchRecord] = None
        self._batch_counter = 0

        self._feed_index = 0
        self._mixing_elapsed_s = 0.0
        self._conditioning_stable_since: Optional[float] = None
        self._unit_index = 1
        self._total_filled = 0
        self._unit_accepted = False
        self._last_fill_volume: Optional[float] = None
        self._fault_reason: Optional[str] = None

        self._state_entered_at = 0.0
        self._deadline_s: Optional[float] = None

    # -- helpers -----------------------------------------------------

    def _enter_state(self, new_state: State, time_s: float, deadline: Optional[float]) -> None:
        self.state = new_state
        self._state_entered_at = time_s
        self._deadline_s = deadline

    def _finalize_batch_result(self, time_s: float) -> None:
        checks = self.batch.checks
        if any(v == FAIL for v in checks.values()):
            result = FAIL
        elif any(v == NOT_EVALUATED for v in checks.values()):
            result = NOT_EVALUATED
        else:
            result = PASS
        self.batch.final_result = result
        self.batch.final_result_time_s = time_s
        self.batch.log_event(time_s, "BATCH_RESULT", result)

    def _enter_fault(self, time_s: float, reason: str, failed_check: Optional[str] = None) -> Outputs:
        self._fault_reason = reason
        if self.batch is not None:
            if failed_check is not None:
                self.batch.checks[failed_check] = FAIL
            self.batch.log_event(time_s, "FAULT", reason)
            self._finalize_batch_result(time_s)
        self._enter_state(State.FAULT_HOLD, time_s, deadline=None)
        return Outputs()

    def _init_batch(self, time_s: float) -> None:
        self._batch_counter += 1
        batch_id = f"BATCH-{self._batch_counter:04d}"
        self.batch = BatchRecord(
            batch_id=batch_id,
            started_at_s=time_s,
            recipe_snapshot=[
                {
                    "feed": f.name,
                    "target_mass_g": f.target_mass_g,
                    "density_g_per_ml": f.density_g_per_ml,
                    "manual_addition": f.manual_addition,
                }
                for f in self.recipe
            ],
        )
        self.batch.log_event(time_s, "INFO", "Batch initialised")
        self._feed_index = 0
        self._total_filled = 0
        self._unit_index = 1
        self._unit_accepted = False
        self._fault_reason = None

    def _required_sensor_missing(self, r: Readings) -> Optional[str]:
        if self.state in TEMP_MONITORED_STATES and r.temp_c is None:
            return "Temperature sensor reading missing"
        if self.state == State.DOSING and r.dose_mass_g is None:
            return "Feed mass sensor reading missing"
        if self.state == State.MIXING and r.mixer_rpm is None:
            return "Mixer speed sensor reading missing"
        if self.state == State.FILLING and r.fill_volume_ml is None:
            return "Fill volume sensor reading missing"
        return None

    # -- main entry point --------------------------------------------

    def scan(self, r: Readings) -> Outputs:
        t = r.time_s
        outputs = Outputs()  # default every equipment request to OFF

        if self.state in ACTIVE_PROCESS_STATES:
            if r.equipment_trip:
                return self._enter_fault(t, "Equipment trip")
            missing = self._required_sensor_missing(r)
            if missing is not None:
                return self._enter_fault(t, missing)
            if self._deadline_s is not None and (t - self._state_entered_at) > self._deadline_s:
                return self._enter_fault(t, "Required step incomplete")
            if self.state in TEMP_MONITORED_STATES and not config.temperature_in_band(r.temp_c):
                return self._enter_fault(t, "Temperature excursion", failed_check="temperature_band")
        elif self.state in DEADLINE_ONLY_STATES:
            if self._deadline_s is not None and (t - self._state_entered_at) > self._deadline_s:
                return self._enter_fault(t, "Required step incomplete")

        handler = {
            State.IDLE: self._handle_idle,
            State.PRECHECK: self._handle_precheck,
            State.DOSING: self._handle_dosing,
            State.MIXING: self._handle_mixing,
            State.CONDITIONING: self._handle_conditioning,
            State.IN_PROCESS_QC: self._handle_in_process_qc,
            State.FILLING: self._handle_filling,
            State.FINAL_QC: self._handle_final_qc,
            State.COMPLETE: self._handle_complete,
            State.FAULT_HOLD: self._handle_fault_hold,
            State.RESET: self._handle_reset,
        }[self.state]
        return handler(r, outputs)

    # -- per-state handlers -------------------------------------------

    def _handle_idle(self, r: Readings, outputs: Outputs) -> Outputs:
        if r.start_pressed:
            self._enter_state(State.PRECHECK, r.time_s, deadline=config.PRECHECK_DEADLINE_S)
        return outputs

    def _handle_precheck(self, r: Readings, outputs: Outputs) -> Outputs:
        if r.recipe_valid is False:
            return self._enter_fault(r.time_s, "Invalid recipe")
        if r.equipment_ready and r.recipe_valid:
            self._init_batch(r.time_s)
            self._enter_state(State.DOSING, r.time_s, deadline=config.DOSING_DEADLINE_PER_FEED_S)
        return outputs

    def _handle_dosing(self, r: Readings, outputs: Outputs) -> Outputs:
        feed = self.recipe[self._feed_index]
        outputs.pump_feed = None if r.dosing_stopped else feed.name

        if r.dosing_stopped and r.dose_mass_g is not None:
            target = feed.target_mass_g
            actual = r.dose_mass_g
            error_fraction = abs(actual - target) / target
            passed = error_fraction <= config.DOSE_ERROR_MAX_FRACTION
            self.batch.record_feed_dose(feed.name, target, actual, error_fraction, passed)
            if not passed:
                return self._enter_fault(r.time_s, "Dose out of range", failed_check="dose_accuracy")

            self._feed_index += 1
            if self._feed_index < len(self.recipe):
                self._enter_state(State.DOSING, r.time_s, deadline=config.DOSING_DEADLINE_PER_FEED_S)
                # Command the next feed immediately so the plant doesn't see
                # a stale "no feed requested" tick between the two feeds.
                outputs.pump_feed = self.recipe[self._feed_index].name
            else:
                self.batch.checks["dose_accuracy"] = PASS
                total_dosed = sum(d["actual_mass_g"] for d in self.batch.feed_doses)
                total_target = sum(f.target_mass_g for f in self.recipe)
                self.batch.total_dosed_mass_g = total_dosed
                if abs(total_dosed - total_target) > config.BATCH_PREP_TOLERANCE_ML:
                    self.batch.prep_mass_deviation_flagged = True
                    self.batch.log_event(
                        r.time_s,
                        "INFO",
                        f"Prep mass deviation flagged: {total_dosed:.1f} g vs {total_target:.1f} g target "
                        f"(not a PASS criterion)",
                    )
                self._mixing_elapsed_s = 0.0
                self._enter_state(State.MIXING, r.time_s, deadline=config.MIXING_DEADLINE_S)
        return outputs

    def _handle_mixing(self, r: Readings, outputs: Outputs) -> Outputs:
        outputs.mixer_on = True
        outputs.mixer_speed_rpm = config.MIXING_SPEED_TARGET_RPM

        if r.mixer_at_speed:
            deviation = abs(r.mixer_rpm - config.MIXING_SPEED_TARGET_RPM) / config.MIXING_SPEED_TARGET_RPM
            if deviation > config.MIXING_SPEED_TOLERANCE_FRACTION:
                return self._enter_fault(r.time_s, "Mixing check failed")
            self._mixing_elapsed_s += 1.0

        if self._mixing_elapsed_s >= config.MIXING_DURATION_S:
            self._conditioning_stable_since = None
            self._enter_state(State.CONDITIONING, r.time_s, deadline=config.CONDITIONING_DEADLINE_S)
        return outputs

    def _handle_conditioning(self, r: Readings, outputs: Outputs) -> Outputs:
        temp = r.temp_c
        if temp < config.CONDITIONING_TARGET_C:
            outputs.heater_on = True
        elif temp > config.CONDITIONING_TARGET_C:
            outputs.cooler_on = True

        if config.temperature_in_band(temp):
            if self._conditioning_stable_since is None:
                self._conditioning_stable_since = r.time_s
            elif (r.time_s - self._conditioning_stable_since) >= config.CONDITIONING_SETTLE_TIME_S:
                self._enter_state(State.IN_PROCESS_QC, r.time_s, deadline=config.IN_PROCESS_QC_DEADLINE_S)
        else:
            self._conditioning_stable_since = None
        return outputs

    def _handle_in_process_qc(self, r: Readings, outputs: Outputs) -> Outputs:
        if r.xanthan_visual_ok is False:
            return self._enter_fault(r.time_s, "In-process QC failed: xanthan dispersion", failed_check="xanthan_visual")
        if r.tracer_cv_percent is not None and r.tracer_cv_percent > config.TRACER_CV_MAX_PERCENT:
            return self._enter_fault(r.time_s, "In-process QC failed: tracer CV", failed_check="tracer_cv")

        if r.tracer_cv_percent is not None and r.xanthan_visual_ok is True:
            self.batch.tracer_cv_percent = r.tracer_cv_percent
            self.batch.checks["tracer_cv"] = PASS
            self.batch.checks["xanthan_visual"] = PASS
            self._unit_index = 1
            self._total_filled = 0
            self._unit_accepted = False
            self._enter_state(State.FILLING, r.time_s, deadline=config.FILLING_DEADLINE_PER_UNIT_S)
        return outputs

    def _handle_filling(self, r: Readings, outputs: Outputs) -> Outputs:
        outputs.fill_pump_on = not bool(r.fill_stopped)
        if r.fill_stopped and r.fill_volume_ml is not None:
            self._last_fill_volume = r.fill_volume_ml
            self._enter_state(State.FINAL_QC, r.time_s, deadline=config.FINAL_QC_DEADLINE_S)
        return outputs

    def _handle_final_qc(self, r: Readings, outputs: Outputs) -> Outputs:
        t = r.time_s

        if not self._unit_accepted:
            volume = self._last_fill_volume
            u = config.FILL_MEASUREMENT_UNCERTAINTY_ML
            lower = config.FILL_MIN_ML + u
            upper = config.FILL_MAX_ML - u
            passed = lower <= volume <= upper
            self.batch.record_fill(self._unit_index, volume, passed)
            if not passed:
                return self._enter_fault(t, "Fill out of range", failed_check="fill_volumes")

            self._total_filled += 1
            self._unit_accepted = True
            outputs.cleaning_on = True
            self._enter_state(State.FINAL_QC, t, deadline=config.CLEANING_DEADLINE_S)
            return outputs

        # Unit already counted; waiting on cleaning verification.
        outputs.cleaning_on = not bool(r.cleaning_done)
        if r.cleaning_done:
            if self._total_filled < config.FILL_COUNT:
                self._unit_index += 1
                self._unit_accepted = False
                if self.fill_loop_return_state == State.DOSING:
                    self._feed_index = 0
                    self._enter_state(State.DOSING, t, deadline=config.DOSING_DEADLINE_PER_FEED_S)
                else:
                    self._enter_state(State.FILLING, t, deadline=config.FILLING_DEADLINE_PER_UNIT_S)
            else:
                if self.batch.checks["fill_volumes"] != FAIL:
                    self.batch.checks["fill_volumes"] = PASS
                u = config.FILL_MEASUREMENT_UNCERTAINTY_ML
                total_guarded = sum(f["volume_ml"] - u for f in self.batch.fills)
                self.batch.total_accepted_guarded_ml = total_guarded
                if total_guarded < config.TOTAL_ACCEPTED_MIN_ML:
                    return self._enter_fault(
                        t, "Batch QC failed: total accepted output below minimum", failed_check="total_accepted_output"
                    )
                self.batch.checks["total_accepted_output"] = PASS
                if self.batch.checks["temperature_band"] != FAIL:
                    self.batch.checks["temperature_band"] = PASS
                self._finalize_batch_result(t)
                self._enter_state(State.COMPLETE, t, deadline=None)
        return outputs

    def _handle_complete(self, r: Readings, outputs: Outputs) -> Outputs:
        if r.close_batch_pressed:
            self._enter_state(State.IDLE, r.time_s, deadline=None)
        return outputs

    def _handle_fault_hold(self, r: Readings, outputs: Outputs) -> Outputs:
        if r.reset_pressed and r.reset_recovery_ok:
            self._enter_state(State.RESET, r.time_s, deadline=config.RESET_DEADLINE_S)
        return outputs

    def _handle_reset(self, r: Readings, outputs: Outputs) -> Outputs:
        if r.reset_recovery_ok is False:
            return self._enter_fault(r.time_s, "Reset failed")
        if r.reset_recovery_ok:
            self._fault_reason = None
            self._mixing_elapsed_s = 0.0
            self._conditioning_stable_since = None
            self._enter_state(State.IDLE, r.time_s, deadline=None)
        return outputs
