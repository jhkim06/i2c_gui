#!/usr/bin/env python3
"""Redraw saved BL/NW, 1V2 rail readback and IV plots without accessing measurement hardware.

Use --all for both histories, optionally with --only iv or --only bl-nw.
The original single-scan --chip-name/--start/--end interface remains available.
"""

from __future__ import annotations

import argparse
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
import math
import os
import re
import sqlite3
import sys
from pathlib import Path

PIXELS = {(row, col) for row in range(16) for col in range(16)}


def connect_read_only(path: Path) -> sqlite3.Connection:
    if not path.is_file():
        raise FileNotFoundError(path)
    connection = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    return connection


def baseline_rows_query(connection: sqlite3.Connection) -> str:
    """Select pixels with the registered filename timestamp when supported."""
    pixels = {column[1] for column in connection.execute("PRAGMA table_info(baselines)")}
    scans = {column[1] for column in connection.execute("PRAGMA table_info(baseline_scans)")}
    if "scan_id" in pixels and {"scan_id", "plot_timestamp"} <= scans:
        return (
            "SELECT b.rowid AS rowid, b.*, s.plot_timestamp AS registered_plot_timestamp "
            "FROM baselines AS b LEFT JOIN baseline_scans AS s ON b.scan_id = s.scan_id"
        )
    return "SELECT b.rowid AS rowid, b.*, NULL AS registered_plot_timestamp FROM baselines AS b"


def baseline_scans(path: Path, chip_name: str | None = None):
    """Group by the next (0,0) row, never by chip name or notes alone."""
    with connect_read_only(path) as connection:
        query = baseline_rows_query(connection)
        params = ()
        if chip_name:
            query += " WHERE b.chip_name = ?"
            params = (chip_name,)
        scan = []
        for row in connection.execute(query + " ORDER BY b.rowid", params):
            if (row["row"], row["col"]) == (0, 0):
                if scan:
                    yield scan
                scan = [row]
            elif scan:
                scan.append(row)
        if scan:
            yield scan


def valid_scan(rows) -> bool:
    return (len(rows) == 256
            and len({row["chip_name"] for row in rows}) == 1
            and {(row["row"], row["col"]) for row in rows} == PIXELS
            and all(row["baseline"] is not None and row["noise_width"] is not None
                    for row in rows))


def iv_runs(path: Path, chip_name: str | None = None):
    with connect_read_only(path) as connection:
        query = "SELECT * FROM iv_measurements"
        params = ()
        if chip_name:
            query += " WHERE chip_name = ?"
            params = (chip_name,)
        key = None
        run = []
        for row in connection.execute(query + " ORDER BY run_timestamp, chip_name, step", params):
            new_key = (row["run_timestamp"], row["chip_name"])
            if key is not None and new_key != key:
                yield run
                run = []
            key = new_key
            run.append(dict(row))
        if run:
            yield run


def figure_dir(root: Path, chip_name: str) -> Path:
    from smu_etroc_calibration_loop import safe_filename_part

    return root / "by_hybrid_name" / safe_filename_part(chip_name)


def baseline_timestamp(rows) -> str:
    if "registered_plot_timestamp" in rows[0].keys():
        timestamps = {row["registered_plot_timestamp"] for row in rows}
        if len(timestamps) == 1:
            registered = next(iter(timestamps))
            if isinstance(registered, str) and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}_[0-9]{2}-[0-9]{2}-[0-9]{2}", registered):
                return registered
    # Legacy pixels may predate registered scan timestamps.
    return str(rows[-1]["timestamp"]).split(".", 1)[0].replace(" ", "_").replace(":", "-")


RAIL_COLUMNS = ("rail_meas_voltage_V", "rail_meas_current_A")


def has_rail_samples(rows) -> bool:
    if not all(column in rows[0].keys() for column in RAIL_COLUMNS):
        return False
    for row in rows:
        for column in RAIL_COLUMNS:
            try:
                if math.isfinite(float(row[column])):
                    return True
            except (TypeError, ValueError):
                continue
    return False


def draw_baseline(rows, directory: Path, *, dry_run: bool, overwrite: bool,
                  duplicate_timestamp: bool = False) -> int:
    from i2c_gui2_helpers import i2c_connection

    chip = str(rows[0]["chip_name"])
    stamp = baseline_timestamp(rows)
    if duplicate_timestamp:
        stamp += f"_rowid{rows[0]['rowid']}"
    paths = [directory / f"{chip}_BL_NW_{kind}_{stamp}.png"
             for kind in ("2D_map", "1D_hist")]
    draw_bl_nw = overwrite or not any(path.exists() for path in paths)
    if not draw_bl_nw:
        print(f"Skip existing BL/NW scan: {chip}, rowid {rows[0]['rowid']}")
    rail_path = directory / f"{chip}_CH1_voltage_current_1D_hist_{stamp}.png"
    draw_rail = has_rail_samples(rows) and (overwrite or not rail_path.exists())
    planned = paths if draw_bl_nw else []
    if draw_rail:
        planned.append(rail_path)
    if dry_run or not planned:
        for path in planned:
            print(f"Would draw: {path}")
        return len(planned)
    import pandas as pd

    directory.mkdir(parents=True, exist_ok=True)
    data = pd.DataFrame([dict(row) for row in rows])
    notes = data["save_notes"].dropna().unique()
    note = str(notes[0]) if len(notes) else ""
    import matplotlib as mpl
    import matplotlib.pyplot as plt

    try:
        # The BL/NW helpers apply the CMS rcParams globally. In a batch this
        # would otherwise leak into later IV figures (normally a new process).
        with mpl.rc_context():
            if draw_bl_nw:
                pivot = data.pivot(index="row", columns="col", values=["baseline", "noise_width"])
                i2c_connection.make_BL_NW_2D_maps(pivot, chip, note, directory, stamp)
                i2c_connection.make_BL_NW_1D_hists(data, chip, note, directory, stamp)
            if draw_rail:
                i2c_connection.make_rail_readback_1D_plot(data, chip, note, directory, stamp)
    finally:
        # The acquisition helpers keep figures open for interactive use. A
        # historical batch must release them after each 256-pixel scan.
        plt.close("all")
    return len(planned)


def run_note(rows: list[dict]) -> str:
    # New per-step notes end in BV=<voltage>V. Legacy voltage-specific notes
    # cannot reconstruct the original run-level note, so omit them.
    notes = [str(row.get("save_notes") or "") for row in rows]
    bases = [re.sub(r"(?:\s+)?BV=-?\d+(?:\.\d+)?V$", "", note).strip()
             for note in notes]
    return bases[0] if bases and all(base == bases[0] for base in bases) else ""


def draw_iv(rows: list[dict], directory: Path, *, sweep: str,
            dry_run: bool, overwrite: bool, lgad_references: dict | None = None,
            lgad_log_scale: bool = False, log_current: bool = False, output_format: str = "png") -> int:
    from smu_etroc_calibration_loop import (
        plot_iv_curve, safe_filename_part, select_iv_sweep_rows,
    )

    chip = str(rows[0]["chip_name"] or "unknown")
    note = run_note(rows)
    label = safe_filename_part(f"{chip}_{note}" if note else chip)
    stem = f"{label}_IV_curve_{rows[0]['run_timestamp']}"
    path = directory / f"{stem}{'_log_scale' if log_current else ''}.{output_format}"
    sweep_rows = select_iv_sweep_rows(rows, sweep)
    if not sweep_rows:
        print(f"Skip IV run without plottable current: {chip}, {rows[0]['run_timestamp']}")
        return 0
    has_positive_current = any(abs(float(row["before_current_A"])) > 0 for row in sweep_rows)
    if log_current and not has_positive_current:
        print(f"Skip log-scale IV for {chip}: no positive current magnitudes", file=sys.stderr)
        return 0
    draw_local = overwrite or not path.exists()
    if not draw_local:
        print(f"Skip existing IV plot: {path}")

    suffix = "_LGAD_reference_log_scale" if lgad_log_scale else "_LGAD_reference"
    if log_current and not lgad_log_scale:
        suffix = "_LGAD_reference_hybrid_range_log_scale"
    comparison = path.with_name(f"{stem}{suffix}.{output_format}")
    reference = None
    if lgad_references is not None and (overwrite or not comparison.exists()):
        if chip not in lgad_references:
            from lgad_iv_reference import official_lgad_iv

            try:
                ref = official_lgad_iv(chip)
                ref_label = f"Official LGAD {ref.sensor}\n{ref.serial} (test {ref.test_id})"
                lgad_references[chip] = (ref_label, ref.points)
                print(f"{chip}: using official Sensor IV {ref.test_id} ({ref.serial})")
            except (OSError, ValueError, TypeError, KeyError, AttributeError) as error:
                lgad_references[chip] = None
                print(f"Skip LGAD comparison for {chip}: {error}", file=sys.stderr)
        reference = lgad_references[chip]
        if reference is not None and lgad_log_scale:
            label, points = reference
            points = tuple((voltage, current) for voltage, current in points if current > 0)
            if points and has_positive_current:
                reference = (label, points)
            else:
                print(f"Skip log-scale LGAD comparison for {chip}: both curves need positive current points",
                      file=sys.stderr)
                reference = None
        elif reference is not None:
            label, points = reference
            max_hv = max(abs(float(row["applied_voltage_V"])) for row in sweep_rows)
            points_in_range = tuple(point for point in points if point[0] <= max_hv)
            if log_current:
                points_in_range = tuple(point for point in points_in_range if point[1] > 0)
            if points_in_range:
                reference = (label, points_in_range)
            else:
                print(f"Skip LGAD comparison for {chip}: no reference points up to {max_hv:g} V",
                      file=sys.stderr)
                reference = None

    if dry_run:
        if draw_local:
            print(f"Would draw: {path}")
        if reference is not None:
            print(f"Would draw: {comparison}")
        return int(draw_local) + int(reference is not None)
    if not draw_local and reference is None:
        return 0

    import matplotlib as mpl

    with mpl.rc_context(rc=mpl.rcParamsOrig):
        count = 0
        if draw_local:
            count += int(plot_iv_curve(
                rows, path, chip_name=chip, save_notes=note, sweep=sweep, log_current=log_current,
            ) is not None)
        if reference is not None:
            count += int(plot_iv_curve(
                rows, comparison, chip_name=chip, save_notes=note, sweep=sweep, reference=reference,
                log_current=lgad_log_scale or log_current,
                limit_reference_to_hybrid=not lgad_log_scale,
            ) is not None)
        return count


def select_representative_iv(chip, candidates, include_reference=False):
    """Choose the local run with the least mean absolute current difference."""
    import numpy as np

    from lgad_iv_reference import official_lgad_iv

    if len(candidates) == 1:
        timestamp, points = candidates[0]
        if not include_reference:
            return timestamp, points, "only eligible local run", None
        try:
            ref = official_lgad_iv(chip)
        except (OSError, ValueError, TypeError, KeyError, AttributeError) as error:
            return timestamp, points, f"only eligible local run; official reference unavailable ({error})", None
        return timestamp, points, f"only eligible local run; official test {ref.test_id}", ref

    ref = None

    # The full sweep can visit a voltage more than once.
    def knots(points):
        by_voltage = defaultdict(list)
        for voltage, current in points:
            by_voltage[voltage].append(current)
        voltages = sorted(by_voltage)
        return voltages, [np.median(by_voltage[voltage]) for voltage in voltages]

    try:
        ref = official_lgad_iv(chip)
        ref_voltage, ref_current = knots(ref.points)
        if len(ref_voltage) < 2:
            raise ValueError("official reference has fewer than two distinct voltages")
        eligible = []
        for timestamp, points in candidates:
            voltage, current = knots(points)
            if len(voltage) >= 2 and max(voltage[0], ref_voltage[0]) < min(voltage[-1], ref_voltage[-1]):
                eligible.append((timestamp, points, voltage, current))
        if not eligible:
            raise ValueError("no local run overlaps the official reference over a voltage interval")
        lower = max(ref_voltage[0], max(item[2][0] for item in eligible))
        upper = min(ref_voltage[-1], min(item[2][-1] for item in eligible))
        if lower >= upper:
            raise ValueError("local runs and the official reference have no shared voltage interval")
        grid = np.linspace(lower, upper, 101)
        expected = np.interp(grid, ref_voltage, ref_current)
        # In a tie, keep the latest local run.
        best = None
        for timestamp, points, voltage, current in sorted(eligible, key=lambda item: item[0], reverse=True):
            difference = float(np.mean(np.abs(np.interp(grid, voltage, current) - expected)))
            if best is None or difference < best[0]:
                best = difference, timestamp, points
        difference, timestamp, points = best
        reason = (f"closest to official test {ref.test_id}: mean absolute difference "
                  f"{difference:.4g} µA over {lower:g}–{upper:g} V")
        return timestamp, points, reason, ref if include_reference else None
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as error:
        timestamp, points = max(candidates, key=lambda item: item[0])
        reason = f"latest local run; official comparison unavailable ({error})"
        return timestamp, points, reason, ref if include_reference else None


def draw_bbqc_batch_iv(database: Path, directory: Path, *, batch_filter: str, sweep: str,
                       log_current: bool, dry_run: bool, overwrite: bool, output_format: str = "png",
                       include_references: bool = False) -> int:
    from plot_batch_nw import bbqc_batch_members, bbqc_sensor_families
    from smu_etroc_calibration_loop import (
        IV_FIGSIZE, IV_PLOT_MARGINS, iv_curve_points, safe_filename_part,
    )

    chips = set(bbqc_batch_members([batch_filter]))
    families = bbqc_sensor_families(chips)
    runs = {"FBK": defaultdict(list), "HPK": defaultdict(list)}
    unresolved = set()
    for rows in iv_runs(database):
        chip = rows[0]["chip_name"]
        if chip not in chips:
            continue
        family = families.get(chip)
        if family is None:
            unresolved.add(chip)
            continue
        points = [(v, i) for v, i in iv_curve_points(rows, sweep) if math.isfinite(v) and math.isfinite(i)]
        if points:
            runs[family][chip].append((rows[0]["run_timestamp"], points))

    print(f"BBQC Batch filter {batch_filter!r}: {len(chips)} ETROCs selected.")
    if unresolved:
        print(f"Skipped chips without a unique FBK/HPK pairing: {', '.join(sorted(unresolved))}", file=sys.stderr)

    count = 0
    selections = []
    for family, candidates in runs.items():
        if not candidates:
            print(f"No plottable local IV runs for {family}.")
            continue
        suffix = "_LGAD_reference" if include_references else ""
        if log_current:
            suffix += "_log_scale"
        filename = f"BBQC_batch_{safe_filename_part(batch_filter)}_{family}_IV_curves{suffix}.{output_format}"
        path = directory / filename
        if path.exists() and not overwrite:
            print(f"Skip existing batch IV plot: {path}")
            continue

        names = sorted(candidates)
        with ThreadPoolExecutor(max_workers=6) as executor:
            selected = executor.map(
                lambda chip: select_representative_iv(chip, candidates[chip], include_references), names,
            )
            curves = [(chip, timestamp, points, reason, reference)
                      for chip, (timestamp, points, reason, reference) in zip(names, selected)]
        max_hv = None
        if include_references:
            references = [ref for _, _, _, _, ref in curves if ref is not None
                          and (not log_current or any(i > 0 for _, i in ref.points))]
            if not references:
                print(f"No plottable official LGAD reference curves for {family}.", file=sys.stderr)
                continue
            max_hv = max(v for ref in references for v, _ in ref.points)
            if max_hv <= 0:
                print(f"No positive bias voltages in the official LGAD curves for {family}.", file=sys.stderr)
                continue
            curves = [(chip, timestamp, [(v, i) for v, i in points if v <= max_hv], reason, ref)
                      for chip, timestamp, points, reason, ref in curves]
            available = {ref.test_id for ref in references}
            missing = [chip for chip, _, _, _, ref in curves if ref is None or ref.test_id not in available]
            if missing:
                print(f"{family}: no plottable official curve for {', '.join(missing)}", file=sys.stderr)
            print(f"{family}: {len(references)} official LGAD curves; maximum measured bias {max_hv:g} V.")
        else:
            available = set()
        curves = [(chip, timestamp, points, reason, ref) for chip, timestamp, points, reason, ref in curves
                  if (points and (not log_current or any(i > 0 for _, i in points))) or (ref is not None and ref.test_id in available)]
        if not curves:
            print(f"No selected local IV runs can be drawn for {family}.")
            continue
        print(f"{'Would draw' if dry_run else 'Drawing'}: {path} ({len(curves)} hybrids)")
        if not dry_run:
            import matplotlib
            matplotlib.use("Agg")
            import matplotlib.pyplot as plt
            import mplhep as hep

            with matplotlib.rc_context(rc=matplotlib.rcParamsOrig):
                hep.style.use("CMS")
                columns = min(5, len(curves))
                fig, ax = plt.subplots(figsize=IV_FIGSIZE)
                fig.subplots_adjust(**IV_PLOT_MARGINS)
                try:
                    colors = plt.get_cmap("tab20").colors
                    line_styles = ("-", "--", "-.", ":")
                    for index, (chip, _, points, _, reference) in enumerate(curves):
                        color = colors[index % len(colors)]
                        if points:
                            voltage, current = zip(*points)
                            if log_current:
                                current = [value if value > 0 else math.nan for value in current]
                            ax.plot(voltage, current, marker="o", color=color,
                                    linestyle=line_styles[index // len(colors) % len(line_styles)],
                                    linewidth=1.5, markersize=3, label=chip)
                        if reference is not None and reference.test_id in available:
                            voltage, current = zip(*reference.points)
                            if log_current:
                                current = [value if value > 0 else math.nan for value in current]
                            ax.plot(voltage, current, "s--", color="0.55", linewidth=0.7, markersize=3)
                    if max_hv is not None:
                        ax.set_xlim(0, max_hv)
                    if log_current:
                        ax.set_yscale("log", nonpositive="mask")
                    ax.set_xlabel("Bias Voltage (V)", fontsize=16)
                    ax.set_ylabel("Current (μA)", fontsize=16)
                    ax.tick_params(axis="both", labelsize=13)
                    hep.cms.text(loc=0, ax=ax, fontsize=12, text="ETL Hybrid")
                    ax.set_axisbelow(True)
                    ax.grid(True, color="#d9d9d9", linewidth=1.0)
                    if not include_references:
                        ax.legend(ncol=columns, loc="lower right", fontsize=8,
                                  columnspacing=0.9, handlelength=1.35, frameon=True, framealpha=0.85)
                    directory.mkdir(parents=True, exist_ok=True)
                    fig.savefig(path, dpi=150)
                finally:
                    plt.close(fig)
        selections.extend(
            (family, chip, timestamp, reason) for chip, timestamp, points, reason, _ in curves
            if points and (not log_current or any(i > 0 for _, i in points))
        )
        count += 1

    if selections:
        print(f"Selected IV runs ({'planned' if dry_run else 'plotted'}):")
        print("Sensor family | Hybrid | IV run timestamp | Selection")
        for family, chip, timestamp, reason in selections:
            print(f"{family} | {chip} | {timestamp} | {reason}")
    return count


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--all", action="store_true",
                        help="Redraw all complete BL/NW scans and IV runs")
    parser.add_argument("--only", choices=("iv", "bl-nw"),
                        help="With --all, redraw only IV runs or BL/NW scans with any stored rail readback")
    parser.add_argument("--output-dir", type=Path,
                        default=Path(os.environ.get("ETROC_SQLITE_OUTPUT_DIR",
                                                     Path(__file__).parent / "output")))
    parser.add_argument("--figure-root", type=Path,
                        default=Path(os.environ["ETROC_LOCAL_FIGURE_ROOT"])
                        if os.environ.get("ETROC_LOCAL_FIGURE_ROOT") else None)
    parser.add_argument("--chip-name", help="Optional exact chip_name filter with --all")
    parser.add_argument("--start", help="Single-scan start timestamp, inclusive")
    parser.add_argument("--end", help="Single-scan end timestamp, inclusive")
    parser.add_argument("--db", type=Path, help="Single-scan SQLite override")
    parser.add_argument("--outdir", type=Path, help="Single-scan plot directory")
    parser.add_argument("--iv-sweep", choices=("up", "down", "both"), default="up")
    parser.add_argument("--iv-bbqc-batch", metavar="FILTER",
                        help="draw one selected Hybrid IV per chip in separate FBK and HPK overlays")
    parser.add_argument("--iv-bbqc-lgad-reference", action="store_true",
                        help="with --iv-bbqc-batch, overlay official LGAD IV curves without a legend")
    parser.add_argument("--iv-format", choices=("png", "pdf"), default="png",
                        help="output format for IV plots (default: png)")
    parser.add_argument("--iv-log-scale", action="store_true",
                        help="use a logarithmic current axis for IV plots")
    parser.add_argument("--iv-lgad-reference", action="store_true",
                        help="also overlay the official production 16x16 LGAD IV on each Hybrid IV run")
    parser.add_argument("--iv-lgad-reference-log-scale", action="store_true",
                        help="overlay the full official LGAD IV with logarithmic current")
    parser.add_argument("--overwrite", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    if args.iv_bbqc_lgad_reference and args.iv_bbqc_batch is None:
        parser.error("--iv-bbqc-lgad-reference requires --iv-bbqc-batch")
    use_reference = args.iv_lgad_reference or args.iv_lgad_reference_log_scale
    if args.iv_bbqc_batch is not None:
        args.iv_bbqc_batch = args.iv_bbqc_batch.strip()
        if not args.iv_bbqc_batch:
            parser.error("--iv-bbqc-batch requires a nonempty Batch filter")
        if args.only == "bl-nw" or args.chip_name or use_reference:
            parser.error("--iv-bbqc-batch selects Hybrid IV runs by batch and cannot be combined "
                         "with --only bl-nw, --chip-name, or LGAD reference options")
        args.all, args.only = True, "iv"
    if (use_reference or args.iv_log_scale or args.iv_format != "png") and (not args.all or args.only == "bl-nw"):
        parser.error("IV reference, log-scale and format options require --all with IV plotting enabled")

    if args.all:
        if args.start or args.end or args.db or args.outdir:
            parser.error("--start, --end, --db and --outdir are single-scan options")
        if args.figure_root is None or not args.figure_root.is_absolute():
            parser.error("set ETROC_LOCAL_FIGURE_ROOT or pass an absolute --figure-root")
    elif args.only:
        parser.error("--only requires --all")
    elif not (args.chip_name and args.start and args.end):
        parser.error("single-scan mode requires --chip-name, --start and --end")

    baseline_path = args.db or args.output_dir / "BaselineHistory.sqlite"
    iv_path = args.output_dir / "IVHistory.sqlite"
    count = skipped = 0
    if args.all:
        if args.only != "iv" and not baseline_path.is_file():
            parser.error(f"BL/NW SQLite history not found: {baseline_path}")
        if args.only != "bl-nw" and not iv_path.is_file():
            parser.error(f"IV SQLite history not found: {iv_path}")
        if args.only != "iv":
            seen_stamps: set[tuple[str, str]] = set()
            for rows in baseline_scans(baseline_path, args.chip_name):
                if not valid_scan(rows):
                    skipped += 1
                    continue
                stamp_key = (str(rows[0]["chip_name"]), baseline_timestamp(rows))
                count += draw_baseline(rows, figure_dir(args.figure_root, str(rows[0]["chip_name"])),
                                       dry_run=args.dry_run, overwrite=args.overwrite,
                                       duplicate_timestamp=stamp_key in seen_stamps)
                seen_stamps.add(stamp_key)
        if args.iv_bbqc_batch is not None:
            try:
                count = draw_bbqc_batch_iv(
                    iv_path, args.figure_root, batch_filter=args.iv_bbqc_batch, sweep=args.iv_sweep,
                    log_current=args.iv_log_scale, dry_run=args.dry_run, overwrite=args.overwrite,
                    output_format=args.iv_format, include_references=args.iv_bbqc_lgad_reference,
                )
            except (OSError, ValueError, sqlite3.Error) as error:
                parser.error(str(error))
        elif args.only != "bl-nw":
            lgad_references = {} if use_reference else None
            for rows in iv_runs(iv_path, args.chip_name):
                count += draw_iv(rows, figure_dir(args.figure_root, str(rows[0]["chip_name"] or "unknown")),
                                 sweep=args.iv_sweep, dry_run=args.dry_run, overwrite=args.overwrite,
                                 lgad_references=lgad_references,
                                 lgad_log_scale=args.iv_lgad_reference_log_scale,
                                 log_current=args.iv_log_scale, output_format=args.iv_format)
    else:
        with connect_read_only(baseline_path) as connection:
            rows = connection.execute(
                baseline_rows_query(connection)
                + " WHERE b.chip_name = ? AND b.timestamp >= ? AND b.timestamp <= ? ORDER BY b.rowid",
                (args.chip_name, args.start, args.end),
            ).fetchall()
        if not valid_scan(rows):
            parser.error("time window must select exactly one complete 256-pixel scan")
        directory = args.outdir or (figure_dir(args.figure_root, args.chip_name)
                                    if args.figure_root else Path.cwd())
        count = draw_baseline(rows, directory, dry_run=args.dry_run, overwrite=args.overwrite)
    print(f"{'Planned' if args.dry_run else 'Saved'} {count} plot(s); "
          f"skipped {skipped} incomplete BL/NW scan(s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
