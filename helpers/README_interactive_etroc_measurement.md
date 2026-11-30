# Interactive ETROC measurement

This terminal workflow guides one operator through repeated Bare ETROC or Hybrid
measurements. It calls the existing calibration and IV scripts; it does not
replace their scan logic.

## Start

On the Raspberry Pi with the probe hardware connected:

```bash
source ~/ETL/i2c_gui/helpers/setup_i2c_measurement_env.sh
python interactive_etroc_measurement.py
```

The program asks for the operator, sample type, whether samples are in a Gel-Pak,
and each sample name. For a Gel-Pak session, enter its registry ID (for example,
`gp-e-039`). The separate `gelpak_map.py` helper fetches the public nine-slot
map with a read-only GET and displays A1–C3 at the lower right of the terminal
UI as a top-view 3×3 grid (A1–A3, B1–B3, C1–C3). Full registry labels,
including any suffix after `:`, wrap within their grid cells. The current sample is
highlighted when its name matches a slot. On a narrow terminal the slot map
is compact; widen to at least 80 columns and 20 rows for longer names. The
input marker blinks in the left prompt independently of terminal cursor settings.
Left/Right move within the typed answer, and Backspace/Delete edit at the cursor;
long input scrolls horizontally to keep the edit position visible.
If lookup fails, enter another ID. At the Gel-Pak ID prompt, `n` continues
without a map. `q` goes back one selection prompt: sample name →
Gel-Pak ID (or Gel-Pak yes/no when Gel-Pak mode is off) → Gel-Pak yes/no →
sample type → operator name. `q` at operator-name entry exits the workflow.
No measurement data is sent to the website. In `--plain` mode, the map is
printed once before sample entry.

When measuring from a Gel-Pak, enter `q` at the sample-name prompt to return
to Gel-Pak selection. This lets you load a new map for the next carrier without
restarting the program.
Sample names entered here must follow `W##-number` or `W##_###`. Only the
part before an optional `:` is used: `W15-19:HPK-W64-12` becomes `W15_019`,
and `W15-10` becomes `W15_010`. This canonical `W##_###` name is shown in
the status, stored in prompt history, and passed as `chip_name` to both
measurement scripts. Their SQLite records, plot filenames, and per-sample
figure directories therefore use the same canonical name. Invalid names are
rejected before probe contact begins.
In the terminal UI, Up/Down at the sample-name prompt cycles through all valid
names in the selected Gel-Pak map, as well as names entered for that carrier.
Typing a prefix first searches matching names. Loading another Gel-Pak replaces
these choices with its names. In `--plain` mode, type a name from the printed
map instead; arrow-key selection requires the terminal UI. `q` is not stored.

The default PSU device is auto-detected; use
`--psu-device /dev/usbtmc0` if necessary. The E36312A CH1/CH2 presets come from
`keysight_e36312a_interactive.py` (currently 1.2 V/0.6 A and 1.0 V/0.5 A).
They are printed at startup. For a session-specific override, use for example
`--ch1-current-limit 1.2`. The workflow turns **all three** PSU outputs off
during contact changes and on exit; it turns on only CH1/CH2 after contact.

In an interactive terminal, a text UI keeps the sample, probe/BV contact,
PSU, and ETROC I²C status fixed at the top. Confirmed inactive states
(not contacted, PSU off, I²C not checked/detected) are green; contacted,
PSU on, and I²C detected states are red. Unknown/checking states stay neutral.
Calibration/IV messages scroll in the middle, and the current menu stays
at the bottom. Child scans run with their output streamed into that message
area with Python output unbuffered, so IV progress appears during the scan.
Ctrl-C is forwarded to the child, and the workflow waits for its shutdown
before returning. Use `--plain` for the original scrolling prompts (also used
automatically when stdin/stdout is not a terminal). The separate X11 plot
windows still open outside the terminal UI when a display is available.

## Menus

- Probe contact: PSU off, display trial number, wait for `d` (done) or `q`
  (finish this sample). On `d`, enable CH1/CH2, run `i2cdetect -y 1`, and require
  `0x60`. A missing address switches the PSU off and repeats contact.
- Probe menu: `a` auto-calibration, `b` BV-tip contact, `u` un-contact probe.
  Un-contact waits for operator confirmation and returns to probe contact.
- BV contact: PSU off while positioning the tip, then enable CH1/CH2 and check
  I²C again. `q` cancels BV contact and returns to the probe menu after a fresh
  power-on/I²C check.
- BV menu: `a` auto-calibration, `i` IV scan, `b` un-contact BV tip only, `u`
  un-contact both BV tip and probe. Each un-contact action switches the PSU off
  and waits for confirmation. BV-tip only then restores power/checks I²C and
  returns to the probe menu; both returns to probe contact with power off.

Auto-calibration calls `i2c_test_with_rpi.py` with the optional
10-consecutive-ScanDone-timeout cutoff enabled. It passes operator, sample type,
contact trials, and contact state through `--plot-footer-metadata`, placing that
text once at the bottom center of each BL/NW 2D and 1D figure. The calibration
script supplies the default save notes. BV-menu calibration starts at the
existing zero-bias stage and its plot footer labels that stage as `BV=0 V`.

Each new BL/NW scan gets a `scan_id` in `BaselineHistory.sqlite`. The
`baseline_scans` table records `isHybrid`, `withBVtip`, `BV` in volts, and
`isOfficial`, which starts as `False`. The pixel rows in `baselines` refer to
the scan by `scan_id`. Existing pixel rows have `NULL` for `scan_id`.
Probe-only scans record `NULL` for `BV`, contacted-tip calibration records
`0.0`, and IV calibration records the signed setpoint when bias is applied.
For direct calibrations, use `--is-hybrid` or `--no-is-hybrid`,
`--with-bv-tip` or `--no-with-bv-tip`, and `--bv` when the voltage is known.
Omitted hardware metadata is stored as `NULL`.

IV calls `smu_etroc_calibration_loop.py` with
`iv_configs/experiment_smu_voltage_scan_keithley_2400.json`.
The workflow does not pass `--save-notes` to the IV script; the config supplies
`Keithley 2400`. Each BL/NW plot title adds the step bias (for example,
`Keithley 2400 BV=-100V`), while `--plot-footer-metadata` adds operator and
contact information once at the bottom, identifying this run as a bias sweep.
This config also performs ETROC auto-calibration at **−100 V**. During IV,
SQLite rows and a recoverable plot-job file are saved at the calibration step.
BL/NW PNG rendering starts in the background while the Keithley 2400 remains
at the current bias and the IV sweep continues; the IV script does not wait for
those PNGs before returning. The output stays on between normal voltage steps
and turns off after the final 0 V step (or on a fault). Jobs disappear when
rendering succeeds. Check
`helpers/output/deferred_bl_nw_plots/` for remaining `.json` jobs and their
`.log` files; a failed job can be retried after the bias is off with
`python render_deferred_bl_nw_plots.py JOB.json`. Pass
`--no-defer-bl-nw-plots` directly to the IV script to restore immediate PNG
saving. `--no-show-plots` still only controls X-window display.
If bias shutdown fails, this wrapper stops and asks
the operator to verify that the Keithley output is off before continuing.

The controller only recognizes an exact `60` cell in the `i2cdetect` scan;
`UU` or an empty cell is reported as not confirmed. An I²C ACK shows that an
address responded, not that the device identity has been verified.

## Verification before hardware use

```bash
python -m unittest test_interactive_etroc_measurement.py -v
python interactive_etroc_measurement.py --help
```

These checks use fake instruments and do not operate the PSU, ETROC, or SMU.
