"""Reproducible single-command ML Data Pipeline (LAB3-02).

Validates the immutable Lab 1 dataset in ``data/``, excludes ``warmup`` rows,
verifies strict temporal ordering and absence of data leakage, and atomically
writes four independent CSV splits (``train.csv``, ``val_select.csv``,
``val_cal.csv``, ``test.csv``) plus a deterministic ``data_manifest.json``.

Run:
    python -m ml.prepare_data
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import os
import platform
import shutil
import uuid
import warnings
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

import generate_data
from ml.config import (
    DEFAULT_DATA_DIR,
    DEFAULT_PREPARED_DIR,
    FEATURE_COLUMNS,
    ID_COLUMNS,
    MANIFEST_FILENAME,
    MANIFEST_SCHEMA_VERSION,
    MEAN7_TOLERANCE,
    OUTPUT_COLUMNS,
    REPO_ROOT,
    SEED,
    SOURCE_REQUIRED_COLUMNS,
    SPLIT_FILENAMES,
    SPLIT_ORDER,
    TARGET_COLUMN,
    VAL_CAL_DAYS,
    VAL_SELECT_DAYS,
    WEEKDAY_MAX,
    WEEKDAY_MIN,
)

_EXPECTED_OUTPUT_FILES: frozenset[str] = frozenset(SPLIT_FILENAMES.values()) | {
    MANIFEST_FILENAME
}


class DataValidationError(ValueError):
    """Raised when source data or prepared splits fail integrity or leakage checks."""


def _parse_strict_int(raw: str, field_name: str, *, allow_zero: bool = True) -> int:
    """Parse an integer string strictly without accepting floats or whitespace."""
    if raw is None or raw == "" or raw.strip() != raw:
        raise DataValidationError(f"Invalid empty or padded integer in '{field_name}': {raw!r}")
    try:
        value = int(raw)
    except ValueError as exc:
        raise DataValidationError(f"Non-integer value in '{field_name}': {raw!r}") from exc
    if value < 0 or (not allow_zero and value == 0):
        raise DataValidationError(f"Out-of-range integer in '{field_name}': {value}")
    return value


def _parse_non_negative_finite_float(raw: str, field_name: str) -> float:
    """Parse a finite non-negative float, rejecting NaN, Inf, and negatives."""
    if raw is None or raw == "" or raw.strip() != raw:
        raise DataValidationError(f"Invalid empty or padded float in '{field_name}': {raw!r}")
    try:
        value = float(raw)
    except ValueError as exc:
        raise DataValidationError(f"Non-numeric value in '{field_name}': {raw!r}") from exc
    if not math.isfinite(value) or value < 0.0:
        raise DataValidationError(f"Non-finite or negative float in '{field_name}': {raw!r}")
    return value


def load_source_metadata(data_dir: Path) -> dict[str, Any]:
    """Load and structurally validate Lab 1 ``data/metadata.json``."""
    metadata_path = data_dir / "metadata.json"
    if not metadata_path.is_file():
        raise DataValidationError(f"Missing source metadata file: {metadata_path}")
    try:
        metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise DataValidationError(f"Malformed JSON in {metadata_path}: {exc}") from exc

    for key in ("config", "files", "splits", "model_features"):
        if key not in metadata:
            raise DataValidationError(f"Missing required key '{key}' in {metadata_path}")

    if list(metadata["model_features"]) != list(FEATURE_COLUMNS):
        raise DataValidationError(
            f"Unexpected model_features in metadata.json: {metadata['model_features']!r} "
            f"(expected {list(FEATURE_COLUMNS)!r})"
        )

    for rel_path in generate_data.CSV_PATHS:
        if rel_path not in metadata["files"]:
            raise DataValidationError(f"Missing file entry '{rel_path}' in metadata.json")
        src_path = data_dir / rel_path
        if not src_path.is_file():
            raise DataValidationError(f"Missing source data file: {src_path}")
        expected_sha = metadata["files"][rel_path].get("sha256")
        actual_sha = generate_data.sha256_file(src_path)
        if actual_sha != expected_sha:
            raise DataValidationError(
                f"SHA-256 mismatch for '{rel_path}': expected {expected_sha}, got {actual_sha}"
            )
        expected_size = metadata["files"][rel_path].get("size_bytes")
        actual_size = src_path.stat().st_size
        if expected_size is not None and actual_size != expected_size:
            raise DataValidationError(
                f"Size mismatch for '{rel_path}': expected {expected_size}, got {actual_size}"
            )
    return metadata


def validate_source_headers(data_dir: Path) -> None:
    """Verify exact required CSV column headers for all Lab 1 source files."""
    for rel_path, expected_cols in SOURCE_REQUIRED_COLUMNS.items():
        csv_path = data_dir / rel_path
        with csv_path.open("r", encoding="utf-8", newline="") as stream:
            reader = csv.reader(stream)
            header = next(reader, None)
        if header is None:
            raise DataValidationError(f"Empty CSV file: {rel_path}")
        missing = [col for col in expected_cols if col not in header]
        if missing:
            raise DataValidationError(
                f"Missing required columns in '{rel_path}': {missing}"
            )
        if tuple(header) != expected_cols:
            raise DataValidationError(
                f"Unexpected column schema in '{rel_path}': got {header!r}, "
                f"expected {list(expected_cols)!r}"
            )


def _compute_daily_counts_from_log(
    access_log_path: Path,
    *,
    n_images: int,
    start_date: date,
    days: int,
    expected_requests: int,
) -> Counter[tuple[int, date]]:
    """Aggregate successful user requests per ``(image_id, UTC date)`` strictly."""
    start_dt = datetime.combine(start_date, datetime.min.time(), tzinfo=timezone.utc)
    end_dt = start_dt + timedelta(days=days)
    counts: Counter[tuple[int, date]] = Counter()
    seen_request_ids: set[int] = set()
    prev_stamp: datetime | None = None

    with access_log_path.open("r", encoding="utf-8", newline="") as stream:
        reader = csv.DictReader(stream)
        for row_idx, row in enumerate(reader, start=2):
            if None in row or any(val is None or val == "" for val in row.values()):
                raise DataValidationError(f"Malformed or empty field in access_log.csv line {row_idx}")
            req_id = _parse_strict_int(row["request_id"], "request_id", allow_zero=False)
            image_id = _parse_strict_int(row["image_id"], "image_id", allow_zero=False)
            if req_id in seen_request_ids:
                raise DataValidationError(f"Duplicate request_id {req_id} in access_log.csv")
            if not 1 <= image_id <= n_images:
                raise DataValidationError(f"Out-of-catalog image_id {image_id} in access_log.csv")
            try:
                stamp = datetime.fromisoformat(row["timestamp"].replace("Z", "+00:00"))
            except ValueError as exc:
                raise DataValidationError(
                    f"Invalid timestamp in access_log.csv line {row_idx}: {row['timestamp']!r}"
                ) from exc
            if stamp.tzinfo is None or stamp.utcoffset() is None:
                raise DataValidationError(f"Timezone-naive timestamp in access_log.csv line {row_idx}")
            stamp_utc = stamp.astimezone(timezone.utc)
            if not start_dt <= stamp_utc < end_dt:
                raise DataValidationError(f"Timestamp outside configured window at line {row_idx}")
            if prev_stamp is not None and stamp_utc < prev_stamp:
                raise DataValidationError(f"access_log.csv is not chronologically sorted at line {row_idx}")
            if row["request_type"] != "user" or row["status"] != "success":
                raise DataValidationError(f"Unexpected event scope in access_log.csv line {row_idx}")

            seen_request_ids.add(req_id)
            counts[(image_id, stamp_utc.date())] += 1
            prev_stamp = stamp_utc

    if len(seen_request_ids) != expected_requests:
        raise DataValidationError(
            f"access_log.csv row count mismatch: expected {expected_requests}, got {len(seen_request_ids)}"
        )
    return counts


def _assign_prepared_split(day_index: int, total_days: int) -> str:
    """Map day offset ``0..total_days-1`` to ``warmup`` or one of the 4 prepared splits."""
    val_start = total_days - generate_data.VALIDATION_DAYS - generate_data.TEST_DAYS
    val_cal_start = val_start + VAL_SELECT_DAYS
    test_start = total_days - generate_data.TEST_DAYS

    if generate_data.VALIDATION_DAYS != VAL_SELECT_DAYS + VAL_CAL_DAYS:
        raise DataValidationError("Configured VAL_SELECT_DAYS + VAL_CAL_DAYS != VALIDATION_DAYS")
    if val_start <= generate_data.HISTORY_DAYS:
        raise DataValidationError(
            f"Not enough days ({total_days}) for warmup, train, validation, and test splits"
        )

    if day_index < generate_data.HISTORY_DAYS:
        return "warmup"
    if day_index < val_start:
        return "train"
    if day_index < val_cal_start:
        return "val_select"
    if day_index < test_start:
        return "val_cal"
    return "test"


def validate_and_partition_features(
    data_dir: Path,
    metadata: dict[str, Any],
) -> tuple[dict[str, list[tuple[Any, ...]]], dict[str, Any]]:
    """Validate source data strictly and partition non-warmup rows into 4 splits.

    Explicitly checks:
    - source SHA-256 and Lab 1 generator invariants via ``generate_data.validate``;
    - finite, non-negative values (rejecting NaN/Inf/negatives);
    - uniqueness of ``(image_id, date)`` and full calendar completeness;
    - exact ``weekday`` range (0..6) and calendar consistency;
    - strict past-only computation of ``lag1``, ``lag2``, ``lag7``, ``mean7``
      against ``raw/access_log.csv`` (zero temporal leakage);
    - strict chronological separation ``warmup < train < val_select < val_cal < test``.
    """
    try:
        lab1_check = generate_data.validate(data_dir, metadata)
    except (ValueError, KeyError) as exc:
        raise DataValidationError(f"Lab 1 dataset validation failed: {exc}") from exc

    config = metadata["config"]
    n_images = int(config["n_images"])
    days = int(config["days"])
    start_date = date.fromisoformat(config["start_date"])
    expected_requests = int(config["n_requests"])

    daily_counts = _compute_daily_counts_from_log(
        data_dir / "raw/access_log.csv",
        n_images=n_images,
        start_date=start_date,
        days=days,
        expected_requests=expected_requests,
    )

    split_rows: dict[str, list[tuple[Any, ...]]] = {name: [] for name in SPLIT_ORDER}
    split_dates: dict[str, set[date]] = {name: set() for name in ("warmup",) + SPLIT_ORDER}
    seen_pairs: set[tuple[int, date]] = set()
    warmup_rows = 0

    features_path = data_dir / "processed/daily_features.csv"
    with features_path.open("r", encoding="utf-8", newline="") as stream:
        reader = csv.DictReader(stream)
        for row_idx, row in enumerate(reader, start=2):
            if None in row or any(val is None for val in row.values()):
                raise DataValidationError(f"Malformed row in daily_features.csv line {row_idx}")

            image_id = _parse_strict_int(row["image_id"], "image_id", allow_zero=False)
            try:
                target_date = date.fromisoformat(row["date"])
            except ValueError as exc:
                raise DataValidationError(
                    f"Invalid ISO date in daily_features.csv line {row_idx}: {row['date']!r}"
                ) from exc

            day_index = (target_date - start_date).days
            if not (1 <= image_id <= n_images and 0 <= day_index < days):
                raise DataValidationError(
                    f"Out-of-range (image_id={image_id}, date={target_date}) at line {row_idx}"
                )

            pair = (image_id, target_date)
            if pair in seen_pairs:
                raise DataValidationError(f"Duplicate (image_id, date) pair {pair} at line {row_idx}")
            seen_pairs.add(pair)

            target_count = _parse_strict_int(row["target_count"], "target_count")
            if target_count != daily_counts[pair]:
                raise DataValidationError(
                    f"target_count mismatch for {pair}: got {target_count}, expected {daily_counts[pair]}"
                )

            weekday = _parse_strict_int(row["weekday"], "weekday")
            if not (WEEKDAY_MIN <= weekday <= WEEKDAY_MAX) or weekday != target_date.weekday():
                raise DataValidationError(
                    f"Invalid weekday {weekday} for date {target_date} at line {row_idx}"
                )

            expected_source_split = generate_data.split_name(day_index, days)
            if row["split"] != expected_source_split:
                raise DataValidationError(
                    f"Split label mismatch at line {row_idx}: got {row['split']!r}, "
                    f"expected {expected_source_split!r}"
                )

            prepared_split = _assign_prepared_split(day_index, days)
            split_dates[prepared_split].add(target_date)

            if prepared_split == "warmup":
                warmup_rows += 1
                continue

            # Post-warmup rows must have complete, finite, non-negative past-only features.
            lag1 = _parse_strict_int(row["lag1"], "lag1")
            lag2 = _parse_strict_int(row["lag2"], "lag2")
            lag7 = _parse_strict_int(row["lag7"], "lag7")
            mean7 = _parse_non_negative_finite_float(row["mean7"], "mean7")

            expected_lag1 = daily_counts[(image_id, target_date - timedelta(days=1))]
            expected_lag2 = daily_counts[(image_id, target_date - timedelta(days=2))]
            expected_lag7 = daily_counts[(image_id, target_date - timedelta(days=7))]
            expected_mean7 = (
                sum(daily_counts[(image_id, target_date - timedelta(days=offset))] for offset in range(1, 8))
                / 7.0
            )

            if lag1 != expected_lag1 or lag2 != expected_lag2 or lag7 != expected_lag7:
                raise DataValidationError(
                    f"Past-only lag mismatch for {pair}: "
                    f"got ({lag1}, {lag2}, {lag7}), expected ({expected_lag1}, {expected_lag2}, {expected_lag7})"
                )
            if abs(mean7 - expected_mean7) > MEAN7_TOLERANCE:
                raise DataValidationError(
                    f"Past-only mean7 mismatch for {pair}: got {mean7}, expected {expected_mean7}"
                )

            # Row order matches OUTPUT_COLUMNS:
            # (image_id, date, lag1, lag2, lag7, mean7, weekday, target_count)
            split_rows[prepared_split].append(
                (
                    image_id,
                    target_date.isoformat(),
                    lag1,
                    lag2,
                    lag7,
                    f"{expected_mean7:.9f}",
                    weekday,
                    target_count,
                )
            )

    expected_total_rows = n_images * days
    if len(seen_pairs) != expected_total_rows:
        raise DataValidationError(
            f"Incomplete daily grid: expected {expected_total_rows} rows, got {len(seen_pairs)}"
        )

    _validate_chronological_splits(split_dates, split_rows, n_images=n_images)

    # Deterministic row ordering: by (date ISO ascending, image_id integer ascending).
    for split_name in SPLIT_ORDER:
        split_rows[split_name].sort(key=lambda item: (item[1], item[0]))

    summary = {
        "access_log_rows": lab1_check["access_log_rows"],
        "catalog_images": lab1_check["catalog_images"],
        "observed_images": lab1_check["observed_images"],
        "daily_feature_rows": lab1_check["daily_feature_rows"],
        "warmup_rows_excluded": warmup_rows,
        "prepared_rows_total": sum(len(rows) for rows in split_rows.values()),
        "split_dates": {
            name: (min(dates).isoformat(), max(dates).isoformat(), len(dates))
            for name, dates in split_dates.items()
        },
    }
    return split_rows, summary


def _validate_chronological_splits(
    split_dates: dict[str, set[date]],
    split_rows: dict[str, list[tuple[Any, ...]]],
    *,
    n_images: int,
) -> None:
    """Enforce non-empty splits, zero date overlap, and strict chronological order."""
    ordered_names = ("warmup",) + SPLIT_ORDER
    for name in ordered_names:
        if not split_dates[name]:
            raise DataValidationError(f"Split '{name}' has no dates")

    for prev_name, next_name in zip(ordered_names, ordered_names[1:]):
        prev_max = max(split_dates[prev_name])
        next_min = min(split_dates[next_name])
        if not prev_max < next_min:
            raise DataValidationError(
                f"Chronological overlap between '{prev_name}' (max={prev_max}) "
                f"and '{next_name}' (min={next_min})"
            )

    all_dates: set[date] = set()
    for name in ordered_names:
        overlap = all_dates & split_dates[name]
        if overlap:
            raise DataValidationError(f"Overlapping dates detected in split '{name}': {sorted(overlap)}")
        all_dates |= split_dates[name]

    for name in SPLIT_ORDER:
        expected_rows = len(split_dates[name]) * n_images
        if len(split_rows[name]) != expected_rows:
            raise DataValidationError(
                f"Split '{name}' row count mismatch: expected {expected_rows}, got {len(split_rows[name])}"
            )


def write_split_csv(path: Path, rows: list[tuple[Any, ...]]) -> None:
    """Write a prepared split CSV deterministically using UTF-8 and LF endings."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.writer(stream, lineterminator="\n")
        writer.writerow(OUTPUT_COLUMNS)
        writer.writerows(rows)


def _norm_path(path: Path) -> Path:
    """Resolve and normalize path casing for safe cross-platform path containment checks."""
    return Path(os.path.normcase(str(path.resolve(strict=False))))


def _validate_safe_output_dir(data_dir: Path, output_dir: Path) -> None:
    """Reject unsafe output targets before performing any filesystem writes or renames.

    Forbids:
    - filesystem root;
    - repository root or any ancestor of repository root;
    - source ``data_dir``, any path inside ``data_dir``, or any ancestor of ``data_dir``;
    - any existing non-directory or non-empty directory not owned by Data Pipeline;
    - missing ``output_dir`` when a leftover ``.backup_*`` from an interrupted crash exists.
    """
    data_norm = _norm_path(data_dir)
    out_resolved = output_dir.resolve(strict=False)
    out_norm = _norm_path(output_dir)
    repo_norm = _norm_path(REPO_ROOT)

    if out_norm == out_norm.parent:
        raise DataValidationError(f"Refusing to use filesystem root as output_dir: {output_dir}")
    if out_norm == repo_norm or repo_norm.is_relative_to(out_norm):
        raise DataValidationError(
            f"Refusing to overwrite repository root or its ancestor: {output_dir}"
        )
    if out_norm == data_norm or out_norm.is_relative_to(data_norm):
        raise DataValidationError(
            f"Refusing to write inside or overwrite source data_dir: {output_dir}"
        )
    if data_norm.is_relative_to(out_norm):
        raise DataValidationError(
            f"Refusing to overwrite a parent directory of source data_dir: {output_dir}"
        )

    if out_resolved.parent.is_dir():
        leftover_backups = sorted(
            p for p in out_resolved.parent.glob(f".backup_{out_resolved.name}_*") if p.is_dir()
        )
        if leftover_backups:
            names = ", ".join(p.name for p in leftover_backups)
            if not out_resolved.exists():
                raise DataValidationError(
                    f"Output directory '{out_resolved.name}' is missing, but leftover backup "
                    f"directory(ies) from an interrupted publication exist ({names}). "
                    "Inspect and restore or remove the backup before re-running."
                )
            warnings.warn(
                f"Leftover backup directory(ies) from a prior interrupted publication found "
                f"alongside '{out_resolved.name}': {names}",
                RuntimeWarning,
                stacklevel=2,
            )

    if out_resolved.exists():
        if not out_resolved.is_dir():
            raise DataValidationError(f"output_dir exists and is not a directory: {output_dir}")
        entries = list(out_resolved.iterdir())
        if entries:
            has_manifest = (out_resolved / MANIFEST_FILENAME).is_file()
            all_known_files = all(
                entry.is_file() and entry.name in _EXPECTED_OUTPUT_FILES for entry in entries
            )
            if not (has_manifest and all_known_files):
                raise DataValidationError(
                    f"Refusing to overwrite non-empty directory not owned by Data Pipeline: {output_dir}"
                )


def _publish_directory_atomically(staging_dir: Path, output_dir: Path) -> None:
    """Atomically publish ``staging_dir`` to ``output_dir`` across POSIX and Windows.

    Ensures ``output_dir`` never contains partial artifacts if staging or swapping fails.
    Note: on platforms where renaming a directory over an existing non-empty directory is
    not a single atomic syscall (e.g. Windows), replacing an existing ``output_dir`` uses
    a two-rename swap via a sibling ``.backup_*`` directory. An exception during the
    second rename rolls back ``backup_dir -> output_dir``; an abrupt process kill between
    the two renames is detected on the next run via ``_validate_safe_output_dir``.
    """
    output_dir.parent.mkdir(parents=True, exist_ok=True)
    if not output_dir.exists():
        staging_dir.rename(output_dir)
        return

    backup_dir = output_dir.parent / f".backup_{output_dir.name}_{uuid.uuid4().hex}"
    output_dir.rename(backup_dir)
    try:
        staging_dir.rename(output_dir)
    except Exception:
        if not output_dir.exists() and backup_dir.exists():
            backup_dir.rename(output_dir)
        raise
    else:
        shutil.rmtree(backup_dir, ignore_errors=True)


def prepare_data(
    data_dir: Path = DEFAULT_DATA_DIR,
    output_dir: Path = DEFAULT_PREPARED_DIR,
) -> dict[str, Any]:
    """Run the end-to-end deterministic Data Pipeline and return the manifest dict."""
    data_dir = Path(data_dir)
    output_dir = Path(output_dir)

    _validate_safe_output_dir(data_dir, output_dir)

    metadata = load_source_metadata(data_dir)
    validate_source_headers(data_dir)
    split_rows, summary = validate_and_partition_features(data_dir, metadata)

    output_dir.parent.mkdir(parents=True, exist_ok=True)
    staging_dir = output_dir.parent / f".staging_{output_dir.name}_{uuid.uuid4().hex}"
    staging_dir.mkdir(parents=True, exist_ok=False)

    try:
        prepared_files: dict[str, dict[str, Any]] = {}
        splits_manifest: dict[str, dict[str, Any]] = {}

        for split_name in SPLIT_ORDER:
            filename = SPLIT_FILENAMES[split_name]
            staged_file = staging_dir / filename
            write_split_csv(staged_file, split_rows[split_name])
            start_iso, end_iso, n_dates = summary["split_dates"][split_name]
            file_sha = generate_data.sha256_file(staged_file)
            file_size = staged_file.stat().st_size

            prepared_files[filename] = {
                "sha256": file_sha,
                "size_bytes": file_size,
            }
            splits_manifest[split_name] = {
                "file": filename,
                "start_date": start_iso,
                "end_date": end_iso,
                "n_dates": n_dates,
                "n_rows": len(split_rows[split_name]),
                "sha256": file_sha,
                "size_bytes": file_size,
            }

        warmup_start, warmup_end, warmup_dates = summary["split_dates"]["warmup"]
        manifest: dict[str, Any] = {
            "schema_version": MANIFEST_SCHEMA_VERSION,
            "seed": SEED,
            "id_columns": list(ID_COLUMNS),
            "feature_columns": list(FEATURE_COLUMNS),
            "target_column": TARGET_COLUMN,
            "output_columns": list(OUTPUT_COLUMNS),
            "source_metadata_sha256": generate_data.sha256_file(data_dir / "metadata.json"),
            "source_files": {
                rel_path: {
                    "sha256": metadata["files"][rel_path]["sha256"],
                    "size_bytes": metadata["files"][rel_path]["size_bytes"],
                }
                for rel_path in generate_data.CSV_PATHS
            },
            "excluded_warmup": {
                "start_date": warmup_start,
                "end_date": warmup_end,
                "n_dates": warmup_dates,
                "n_rows": summary["warmup_rows_excluded"],
            },
            "splits": splits_manifest,
            "prepared_files": prepared_files,
            "dataset_summary": {
                "access_log_rows": summary["access_log_rows"],
                "catalog_images": summary["catalog_images"],
                "observed_images": summary["observed_images"],
                "daily_feature_rows": summary["daily_feature_rows"],
                "warmup_rows_excluded": summary["warmup_rows_excluded"],
                "prepared_rows_total": summary["prepared_rows_total"],
            },
            "environment": {
                "python": platform.python_version(),
                "numpy": np.__version__,
                "pandas": pd.__version__,
            },
        }

        manifest_path = staging_dir / MANIFEST_FILENAME
        manifest_path.write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
            newline="\n",
        )

        _publish_directory_atomically(staging_dir, output_dir)
    except Exception:
        shutil.rmtree(staging_dir, ignore_errors=True)
        raise

    return manifest


def main(argv: list[str] | None = None) -> None:
    """CLI entrypoint for ``python -m ml.prepare_data``."""
    parser = argparse.ArgumentParser(
        description="Validate Lab 1 dataset and prepare deterministic train/val_select/val_cal/test CSV splits."
    )
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=DEFAULT_DATA_DIR,
        help="Path to the immutable Lab 1 data directory (default: data).",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=DEFAULT_PREPARED_DIR,
        help="Path to write prepared CSV splits and data_manifest.json.",
    )
    args = parser.parse_args(argv)
    manifest = prepare_data(data_dir=args.data_dir, output_dir=args.output_dir)
    print(json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
