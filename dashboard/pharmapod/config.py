"""
PharmaPod control logic configuration.

Two kinds of numbers live here:

1. REQUIREMENTS taken directly from "Project PharmaPod Version 1 (Revised) -
   Design Basis and Technical Constraints" (sections 4, 6-9, 12-13, 17-18) and
   the Group 3 Subteam Guide / Week 3 tasks. These are cited where they came
   from the design basis.

2. ASSUMPTIONS this subteam (Control Logic) had to invent because the design
   basis does not fix them yet (recipe composition, guard-band widths,
   per-state timeouts, the trial mixing point). Every one of these is marked
   "ASSUMPTION" and should be confirmed with the team / Abdullah before this
   is treated as final.

Nothing here talks to real hardware. Swapping in real sensors/actuators
later should only ever mean changing pharmapod/simulator.py (or adding a
real I/O adapter) -- this file and controller.py stay the same.
"""

from dataclasses import dataclass
from typing import Optional

# ---------------------------------------------------------------------------
# Batch / recipe size (design basis: 500 mL nominal batch; prep target
# 500 +/- 10 mL, recorded/flagged only, NOT a PASS criterion)
# ---------------------------------------------------------------------------
BATCH_NOMINAL_ML = 500.0
BATCH_PREP_TOLERANCE_ML = 10.0  # flag only, never fails the batch


@dataclass(frozen=True)
class FeedSpec:
    name: str
    target_mass_g: float
    density_g_per_ml: Optional[float]  # None for feeds added by hand
    manual_addition: bool = False


# Recipe from "PharmaPod V1 - Process Flow Diagram (revised)", stream table
# (per 500 mL batch at 23 C; 84.85 / 15.00 / 0.10 / 0.05 wt% water /
# glycerol / xanthan / dye):
#   stream 1  water, pumped by P-101, verified on WI-101        438.7 g
#   stream 2  glycerol, pumped by P-102, verified on WI-101      67.6 g
#   stream 3  xanthan slurry: 0.52 g XG (WI-103) in 10.0 g of the glycerol
#             allowance, charged by hand through the charge port 10.52 g
#   stream 4  dye solution by pipette, checked on WI-104          0.26 g
# The mixing timer starts after the dye addition (i.e. when DOSING ends).
RECIPE = [
    FeedSpec(name="water", target_mass_g=438.7, density_g_per_ml=1.00),
    FeedSpec(name="glycerol", target_mass_g=67.6, density_g_per_ml=1.26),
    FeedSpec(name="xanthan_slurry", target_mass_g=10.52, density_g_per_ml=None, manual_addition=True),
    FeedSpec(name="dye", target_mass_g=0.26, density_g_per_ml=None, manual_addition=True),
]

# PFD: estimated mixed-batch density at 23 C ("estimate - measure it").
# Used to convert between fill volume (mL) and the filling scale WI-105 (g).
MIX_DENSITY_G_PER_ML = 1.034

# PFD stream 6: 3 x 5 mL in-process QC samples from SP-1/2/3, ~15.5 g.
QC_SAMPLE_MASS_G = 15.5

# ---------------------------------------------------------------------------
# Dose accuracy (design basis: absolute mass-based error <= 5% per feed)
# ---------------------------------------------------------------------------
DOSE_ERROR_MAX_FRACTION = 0.05

# ---------------------------------------------------------------------------
# Process temperature (design basis: 21-25 C from first dosing until filling
# complete; sensor approx +/-0.5 C)
# ---------------------------------------------------------------------------
TEMP_MIN_C = 21.0
TEMP_MAX_C = 25.0
TEMP_SENSOR_UNCERTAINTY_C = 0.5

# ASSUMPTION: "nudge toward ~23 C" during CONDITIONING (decision 3) and how
# long the temperature must sit in-band before CONDITIONING is considered
# complete (a settling period isn't specified in the docs).
CONDITIONING_TARGET_C = 23.0
CONDITIONING_SETTLE_TIME_S = 30.0


def temperature_in_band(temp_c: Optional[float]) -> bool:
    """True only if the reading, even after allowing for sensor
    uncertainty in the worst direction, is still inside [TEMP_MIN_C,
    TEMP_MAX_C]. A None reading (sensor failure) is never "in band" --
    that is handled as a missing-sensor fault by the controller, not here.
    """
    if temp_c is None:
        return False
    return (temp_c - TEMP_SENSOR_UNCERTAINTY_C) >= TEMP_MIN_C and (
        temp_c + TEMP_SENSOR_UNCERTAINTY_C
    ) <= TEMP_MAX_C


# ---------------------------------------------------------------------------
# Mixing (design basis: start ~400 rpm for ~5 min, investigate 200-600 rpm;
# "these are trial values, so keep them configurable")
# ---------------------------------------------------------------------------
MIXING_SPEED_TARGET_RPM = 400.0
MIXING_SPEED_MIN_RPM = 200.0
MIXING_SPEED_MAX_RPM = 600.0
MIXING_DURATION_S = 5 * 60.0

# ASSUMPTION: how far the confirmed mixer speed is allowed to drift from the
# target while counting mixing time before it counts as a mixing-check
# failure.
MIXING_SPEED_TOLERANCE_FRACTION = 0.10

# ---------------------------------------------------------------------------
# Tracer uniformity / xanthan dispersion (design basis: calibrated
# concentration CV <= 5%, must be a recorded test result; documented visual
# check for dry clumps, never silently passed)
# ---------------------------------------------------------------------------
TRACER_CV_MAX_PERCENT = 5.0

# ---------------------------------------------------------------------------
# Filling (design basis: 4 x nominal 100 mL; each fill 95-105 mL with
# measurement uncertainty; total accepted output >= 400 mL after an
# uncertainty safeguard, evaluated separately from the individual fills)
# ---------------------------------------------------------------------------
FILL_COUNT = 4
FILL_NOMINAL_ML = 100.0
FILL_MIN_ML = 95.0
FILL_MAX_ML = 105.0
TOTAL_ACCEPTED_MIN_ML = 400.0

# ASSUMPTION: measurement uncertainty on the fill volume reading, used as a
# guard band (accept only if 95+u <= v <= 105-u) and subtracted from each
# accepted fill before summing for the total-accepted-output check.
# ASSUMPTION: the per-fill target used by the simulator (decision 5) -- set
# above the 100 mL nominal so that, even after the uncertainty guard band is
# subtracted from all four fills, the >= 400 mL safeguard is still
# achievable with margin in the "normal" scenario.
FILL_MEASUREMENT_UNCERTAINTY_ML = 1.0
FILL_TARGET_ML = 102.0

# ---------------------------------------------------------------------------
# Logging (design basis: >= 1 Hz; label simulated vs measured values)
# ---------------------------------------------------------------------------
LOGGING_RATE_HZ = 1.0  # one controller scan == one simulated second
DATA_SOURCE_LABEL = "SIMULATED"  # no real hardware is attached yet

# ---------------------------------------------------------------------------
# Per-state deadlines / timeouts.
# ASSUMPTION: none of these exact numbers are in the docs except dosing
# (120 s/feed), mixing (+60 s on top of the trial duration) and IN_PROCESS_QC
# (600 s operator entry window), which the brief gave as examples. The rest
# are this subteam's own placeholders, to be reviewed with Abdullah/the team.
# ---------------------------------------------------------------------------
PRECHECK_DEADLINE_S = 60.0
DOSING_DEADLINE_PER_FEED_S = 120.0
MIXING_DEADLINE_S = MIXING_DURATION_S + 60.0
CONDITIONING_DEADLINE_S = 180.0
IN_PROCESS_QC_DEADLINE_S = 600.0
FILLING_DEADLINE_PER_UNIT_S = 120.0
CLEANING_DEADLINE_S = 60.0
FINAL_QC_DEADLINE_S = 60.0
RESET_DEADLINE_S = 60.0

# ---------------------------------------------------------------------------
# Decision 1 (fill-loop config switch) -- NOT YET CONFIRMED WITH THE TEAM.
#
# The .drawio loops FINAL_QC -> DOSING after every accepted fill (cleaning
# in between), which would run 4 separate ~500 mL batches. The written
# design basis describes ONE 500 mL batch, filled 4 times. Pending
# confirmation with Abdullah/the team, this defaults to the design-basis
# reading. Flip to "DOSING" to restore the diagram's literal loop.
# ---------------------------------------------------------------------------
FILL_LOOP_RETURN_STATE = "FILLING"  # "FILLING" (design basis, default) or "DOSING" (diagram as drawn)
