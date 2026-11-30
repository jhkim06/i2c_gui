"""SQLite storage for ETROC BL/NW scans."""

from contextlib import closing
from datetime import datetime
from math import isfinite
import sqlite3

from keysight_e36312a_monitor import ensure_baseline_rail_columns


def validate_bias_metadata(with_bv_tip: bool | None, bv: float | None) -> None:
    if bv is not None and not isfinite(bv):
        raise ValueError("BV must be finite")
    if bv is not None and with_bv_tip is False:
        raise ValueError("BV must be omitted when the bias tip is not contacted")


def append_scan(database, chip_name, plot_timestamp, pixels, *, is_hybrid=None,
                with_bv_tip=None, bv=None) -> int:
    """Store one scan and its pixel measurements in a single transaction."""
    validate_bias_metadata(with_bv_tip, bv)
    if not pixels:
        raise ValueError("Cannot save a BL/NW scan with no pixel measurements")

    with closing(sqlite3.connect(database)) as connection, connection:
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("BEGIN IMMEDIATE")
        connection.execute("""
            CREATE TABLE IF NOT EXISTS baseline_scans (
                scan_id INTEGER PRIMARY KEY,
                chip_name TEXT NOT NULL,
                plot_timestamp TEXT NOT NULL,
                isHybrid INTEGER CHECK (isHybrid IN (0, 1)),
                withBVtip INTEGER CHECK (withBVtip IN (0, 1)),
                BV REAL,
                isOfficial INTEGER NOT NULL DEFAULT 0 CHECK (isOfficial IN (0, 1))
            )
        """)
        connection.execute("""
            CREATE TABLE IF NOT EXISTS baselines (
                row INTEGER, col INTEGER, baseline INTEGER, noise_width INTEGER,
                timestamp TIMESTAMP, chip_name TEXT, save_notes TEXT,
                scan_id INTEGER REFERENCES baseline_scans(scan_id)
            )
        """)
        columns = {column[1] for column in connection.execute("PRAGMA table_info(baselines)")}
        if "scan_id" not in columns:
            connection.execute("ALTER TABLE baselines ADD COLUMN scan_id INTEGER REFERENCES baseline_scans(scan_id)")
        connection.execute("CREATE INDEX IF NOT EXISTS baselines_scan_id_idx ON baselines(scan_id) WHERE scan_id IS NOT NULL")
        cursor = connection.execute(
            "INSERT INTO baseline_scans (chip_name, plot_timestamp, isHybrid, withBVtip, BV) VALUES (?, ?, ?, ?, ?)",
            (chip_name, plot_timestamp, is_hybrid, with_bv_tip, bv),
        )
        scan_id = cursor.lastrowid

        pixel_columns = ["row", "col", "baseline", "noise_width", "timestamp", "chip_name", "save_notes"]
        if "rail_meas_current_A" in pixels[0]:
            ensure_baseline_rail_columns(connection)
            pixel_columns.extend(("rail_sample_time", "rail_meas_voltage_V", "rail_meas_current_A", "rail_measurement_error"))

        def pixel_values(pixel):
            values = (pixel.get(column) for column in pixel_columns)
            return (scan_id, *(value.isoformat(sep=" ") if isinstance(value, datetime) else value for value in values))

        placeholders = ", ".join("?" for _ in range(len(pixel_columns) + 1))
        connection.executemany(
            f"INSERT INTO baselines (scan_id, {', '.join(pixel_columns)}) VALUES ({placeholders})",
            map(pixel_values, pixels),
        )
    return scan_id
