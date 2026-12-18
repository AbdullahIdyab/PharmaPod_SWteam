# PharmaPod V1 – Sensor dashboard (demo)

A web dashboard that shows the live sensor readings from the PharmaPod rig,
makes any alarm or fault obvious, and exports everything to Excel.

The **ESP32 does all the data processing** (filtering, range checks,
timestamps). The dashboard only displays what the ESP32 sends. Until the
hardware exists, `mock_esp32.py` pretends to be the ESP32. It runs the Control
Logic subteam's controller and simulator (`pharmapod/`) and streams the
readings in exactly the format the real ESP32 should use.

```
pharmapod controller + simulator → mock_esp32.py ──(Server-Sent Events)──→ index.html in a browser
                                     ↑ replaced by the real ESP32 later; the page stays the same
```

## Run the demo

Needs Python 3.10+ and nothing else (standard library only).

```bash
cd dashboard
python mock_esp32.py            # then open http://localhost:8000
python mock_esp32.py --speed 20 --port 8080   # optional: faster, other port
```

`--speed 10` (the default) runs 10 simulated seconds per real second, so a
full batch takes about 50 s. Stop the server with Ctrl+C.

The mock starts in **Idle** and only sends sensor readings until you start a
batch from the page: pick a scenario in the **Scenario** list and press
**▶ Start batch**. The batch runs once and then waits for the next Start.
**■ Stop** aborts a running batch (it is recorded as "Stopped by operator").
Start is greyed out while a batch is running.

### Demo controls (shown only when the page is served by the mock)

| Scenario (then ▶ Start batch) / button | What happens |
|---|---|
| Normal batch | Full batch, 4 bottles accepted, result PASS |
| Dose error | Water overdosed by 10 % → batch stops → FAIL |
| Temperature excursion | TT-101 jumps to ~28 °C while mixing → alarm + batch stops |
| Sensor failure | Stirrer speed sensor (SIC-101) gives no data → batch stops → NOT EVALUATED |
| Missing QC result | Tracer CV / xanthan result never entered → timeout (600 process-s) |
| Bad fill | Bottle 2 is under-filled (~93 g) → rejected → FAIL |
| Heater/chiller trip | TSHH-101 trips for 6 s (stops the batch if one is running) |
| 5 V overshoot | 5 V rail starts at 5.63 V (Omar's REV2 PSpice peak) and settles back |
| 24 V supply sag | Supply input drops to 17.2 V for 6 s |
| Lose connection 8 s | The mock stops sending, so the page shows the "no data" alarm |

After a fault, the simulated operator waits 40 process-seconds before pressing
Reset so you can see the fault hold.

## What the page shows

- **Top bar:** connection status, data source (SIMULATED / MEASURED), clock,
  light/dark switch and **Export to Excel**.
- **Batch progress:** the control-logic steps (Idle → … → Complete). The step
  where a fault happened turns red, and the 4 bottles show green ✓ (accepted)
  or red ✕ (rejected).
- **Alarm banner:** green when everything is normal. It turns orange (out of
  range) or red (no data, trip, batch stopped, connection lost) and stays until
  the alarm is acknowledged, so a short event is never missed.
- **Tabs:**
  - **Overview:** one card per sensor with value, status, normal range and a
    mini trend. Click a card to open its trend.
  - **Trends:** a bigger chart for any sensor, with its limits. Hover for
    exact values, and use "Show data table" for the numbers.
  - **Alarms:** each alarm with when it was raised, cleared and acknowledged.
  - **Batch QC:** the six mandatory checks, each bottle, each feed dose and
    the step timeline.
  - **Sensor info:** every sensor, its limits and which document they come from.

### Excel export

**Export to Excel** downloads a real `.xlsx` file (built in the browser, no
internet needed) with these sheets:

1. **Readings:** one row per sample, with the timestamp, process time, batch,
   step, data source, and every channel's value and status.
2. **Alarms:** raised, cleared and acknowledged times, severity, source and
   message.
3. **Batch QC:** one row per batch: result, the six checks, bottles and feed
   doses.
4. **Step log:** every step change with its reason.
5. **Sensors:** tags, limits and sources.

The page keeps up to 20 000 samples, about 5.5 h at 1 Hz. Data lives only in
the open browser tab, so export before closing it.

## Sensors and limits

The sensor list is in `channels.json`. The page and the mock both read that
file, so each limit is defined in one place. The tags come from the revised
process flow diagram (PFD).

| Tag | Sensor | Alarm limits | Source |
|---|---|---|---|
| TT-101 | Vessel temperature | 21–25 °C | Design basis; PFD TIC-101 (SP 23, TAL 21, TAH 25) |
| SIC-101 | Stirrer speed | 200–600 rpm | Design basis; PFD R-101 |
| WI-101 | Vessel mass (load cells) | ≤ 600 g | PFD; the 600 g limit is an **assumption** |
| WI-105 | Filling scale | 98.2–108.6 g | 95–105 mL × ρ 1.034 g/mL (PFD) |
| TI-105 | Fill line temperature | 21–25 °C | PFD; design basis |
| TI-101 / TI-102 | Water / glycerol reservoir temperature | 15–30 °C | **Assumption** (no limit in the documents) |
| JI-101 | Stirrer power | information only | PFD |
| JQ-101 | Batch energy used | ≤ 50 Wh | PFD energy budget; the E-101 share is **estimated** |
| TSHH-101 | Heater/chiller over-temperature trip | trip | PFD E-101 |
| EI-24V | 24 V supply input | 18–30 V | Buck converter report |
| EI-5V | 5 V electronics rail | 4.75–5.25 V | Buck converter report |

The `EI-24V`, `EI-5V` and `JQ-101` tag names are our own. The PFD doesn't
name these channels.

## For the ESP32 code: what to send

The page connects to `GET /events` on the same host and expects
[Server-Sent Events](https://developer.mozilla.org/en-US/docs/Web/API/Server-sent_events)
(the `AsyncEventSource` in ESPAsyncWebServer does this). Send **one message per
second**:

```
data: {"type":"sample", ... }\n\n
```

The ESP32 also needs to serve `index.html` at `/`, plus `style.css`, `xlsx.js`,
`app.js` and `channels.json` under the same names, for example from LittleFS. The page leaves out the demo
controls if `/api/info` doesn't exist.

### Message fields

```jsonc
{
  "type": "sample",
  "seq": 1234,                         // counts up by 1 per message
  "ts": "2026-12-18T16:52:51.120+00:00", // ISO-8601 time of the sample (from NTP/RTC)
  "t_s": 152.0,                        // process time in seconds since the run started
  "source": "MEASURED",                // or "SIMULATED" – required by the design basis
  "scenario": "",                      // mock only
  "state": "MIXING",                   // IDLE PRECHECK DOSING MIXING CONDITIONING IN_PROCESS_QC
                                       // FILLING FINAL_QC COMPLETE FAULT_HOLD RESET
  "fault_reason": null,                // text while in FAULT_HOLD / RESET
  "fill_unit": null,                   // bottle number while FILLING / FINAL_QC
  "fills_done": 0,
  "fill_target": 4,
  "transition": null,                  // {"from":"DOSING","to":"MIXING","reason":"Dose accepted"} on the sample where the step changes
  "events": [],                        // new batch events, e.g. {"time_s":76,"type":"FAULT","message":"Temperature excursion"}
  "batch": {                           // null before the first batch
    "id": "BATCH-0002",
    "feeds":  [{"feed":"water","target_mass_g":438.7,"actual_mass_g":438.56,"error_fraction":0.0003,"passed":true}],
    "fills":  [{"unit":1,"volume_ml":101.9,"mass_g":105.4,"passed":true}],
    "checks": {"dose_accuracy":"PASS","temperature_band":"NOT_EVALUATED","tracer_cv":"NOT_EVALUATED",
               "xanthan_visual":"NOT_EVALUATED","fill_volumes":"NOT_EVALUATED","total_accepted_output":"NOT_EVALUATED"},
    "tracer_cv_percent": null,
    "total_accepted_guarded_ml": null,
    "final_result": null               // "PASS" | "FAIL" | "NOT_EVALUATED" once decided
  },
  "channels": {                        // one entry per tag in channels.json
    "TT-101": {"v": 22.91, "st": "OK"},
    "SIC-101": {"v": null, "st": "NO_DATA"}
  }
}
```

The ESP32 sets the channel status `st`:

| `st` | Meaning | Shown as |
|---|---|---|
| `OK` | Inside limits | green ✓ Normal |
| `LOW` / `HIGH` | Outside limits | orange ▼ / ▲, alarm |
| `NO_DATA` | Sensor gave nothing (`v` = null). Never counts as a pass | red ✕, alarm |
| `TRIP` | Trip contact open (`TSHH-101`, `v` = 1) | red ⚠, alarm |
| `STANDBY` | Valid value, but this channel isn't alarmed in the current step | grey |

If `st` is missing, the page checks the value against `channels.json` itself
as a fallback. If no message arrives for 4 s, the page raises a "No data from
the ESP32" alarm.

## Files

```
dashboard/
  index.html      the dashboard page (markup only; no libraries, works offline)
  style.css       page styles, light and dark themes
  app.js          dashboard logic: live data, alarms, charts, export
  xlsx.js         small .xlsx writer used by Export to Excel
  channels.json   sensor list + limits (shared by the page and the ESP32/mock)
  mock_esp32.py   fake ESP32: runs the simulator and serves the page + /events
  pharmapod/      copy of the Control Logic controller + simulator
                  (recipe updated to the PFD stream table)
```

## Known limitations / to confirm with the team

- **Fill target.** The simulator fills 102 mL per bottle (≈ 105.5 g), which is
  the Control Logic subteam's assumption. The PFD says ≈ 103 g. At 103 g
  (≈ 99.6 mL), the ≥ 400 mL check after the ±1 mL safeguard would fail
  (4 × 98.6 = 394.4 mL), so that needs agreeing first.
- **Simulator vs PFD.** The simulator still cleans between bottles; the PFD
  only rinses at the end of the batch.
- **Estimated channels.** The values for channels the simulator doesn't model
  (reservoir and fill-line temperatures, stirrer power, energy, power rails)
  are rough estimates generated in `mock_esp32.py`.
- **5 V overshoot timing.** The real overshoot lasts ~1.8 ms (Omar's report),
  much too fast for 1 Hz logging. The demo stretches it to a few seconds so it
  can be seen. Catching a real one needs a fast min/max capture on the ESP32
  side.
