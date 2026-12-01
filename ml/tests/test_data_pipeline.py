"""Automated tests for the reproducible ML Data Pipeline (LAB3-02)."""

from __future__ import annotations

import csv
import json
import math
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pandas as pd
import pytest

import generate_data
from ml.config import (
    DEFAULT_DATA_DIR,
    FEATURE_COLUMNS,
    MANIFEST_FILENAME,
    OUTPUT_COLUMNS,
    REPO_ROOT,
    SEED,
    SPLIT_FILENAMES,
    SPLIT_ORDER,
    TARGET_COLUMN,
)
from ml.prepare_data import (
    DataValidationError,
    _compute_daily_counts_from_log,
    main,
    prepare_data,
)


def _write_csv(path: Path, header: list[str], rows: list[tuple[Any, ...]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.writer(stream, lineterminator="\n")
        writer.writerow(header)
        writer.writerows(rows)


def _refresh_metadata_hashes(data_dir: Path) -> dict[str, Any]:
    """Recalculate file SHA-256 and sizes in a temporary test fixture's metadata.json."""
    meta_path = data_dir / "metadata.json"
    metadata = json.loads(meta_path.read_text(encoding="utf-8"))
    for rel in generate_data.CSV_PATHS:
        file_path = data_dir / rel
        metadata["files"][rel] = {
            "sha256": generate_data.sha256_file(file_path),
            "size_bytes": file_path.stat().st_size,
        }
    meta_path.write_text(
        json.dumps(metadata, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    return metadata


def _build_mini_dataset(
    target_dir: Path,
    *,
    n_images: int = 3,
    days: int = 38,
    start_date_str: str = "2026-08-10",
    extra_events: list[tuple[int, int]] | None = None,
) -> Path:
    """Create a minimal valid Lab 1-schema dataset in ``tmp_path`` for fast unit tests.

    ``extra_events`` accepts additional ``(day_index, image_id)`` tuples to inject
    controlled demand changes for temporal non-leakage invariance testing.
    """
    start_date = date.fromisoformat(start_date_str)
    start_dt = datetime.combine(start_date, datetime.min.time(), tzinfo=timezone.utc)
    image_ids = list(range(1, n_images + 1))

    # Deterministic base schedule with varying daily counts (including zeros and peaks).
    raw_events: list[tuple[datetime, int]] = []
    daily: dict[tuple[int, int], int] = Counter()

    for d in range(days):
        for image_id in image_ids:
            count = (d + image_id) % 4
            for k in range(count):
                stamp = start_dt + timedelta(days=d, hours=k % 24, minutes=image_id)
                raw_events.append((stamp, image_id))
                daily[(image_id, d)] += 1

    for d, image_id in extra_events or []:
        stamp = start_dt + timedelta(days=d, hours=23, minutes=59, seconds=image_id)
        raw_events.append((stamp, image_id))
        daily[(image_id, d)] += 1

    raw_events.sort(key=lambda item: (item[0], item[1]))

    _write_csv(target_dir / "raw/images.csv", ["image_id"], [(i,) for i in image_ids])
    _write_csv(
        target_dir / "raw/access_log.csv",
        ["request_id", "timestamp", "image_id", "request_type", "status"],
        [
            (idx, stamp.strftime("%Y-%m-%dT%H:%M:%SZ"), img_id, "user", "success")
            for idx, (stamp, img_id) in enumerate(raw_events, start=1)
        ],
    )

    feature_rows: list[tuple[Any, ...]] = []
    for d in range(days):
        cur_date = start_date + timedelta(days=d)
        for image_id in image_ids:
            lag1 = daily[(image_id, d - 1)] if d >= 1 else ""
            lag2 = daily[(image_id, d - 2)] if d >= 2 else ""
            lag7 = daily[(image_id, d - 7)] if d >= 7 else ""
            mean7 = (
                f"{sum(daily[(image_id, d - k)] for k in range(1, 8)) / 7:.9f}"
                if d >= 7
                else ""
            )
            feature_rows.append(
                (
                    image_id,
                    cur_date.isoformat(),
                    daily[(image_id, d)],
                    lag1,
                    lag2,
                    lag7,
                    mean7,
                    cur_date.weekday(),
                    generate_data.split_name(d, days),
                )
            )

    _write_csv(
        target_dir / "processed/daily_features.csv",
        [
            "image_id",
            "date",
            "target_count",
            "lag1",
            "lag2",
            "lag7",
            "mean7",
            "weekday",
            "split",
        ],
        feature_rows,
    )

    config = {
        "n_images": n_images,
        "n_requests": len(raw_events),
        "days": days,
        "start_date": start_date_str,
        "seed": SEED,
        "zipf_exponent": 1.15,
        "weekly_amplitude": 0.25,
        "day_noise_sigma": 0.15,
        "image_noise_sigma": 0.35,
        "weekday_weights": [1.0] * 7,
        "hour_weights": [1.0] * 24,
    }
    metadata = {
        "generator_version": generate_data.GENERATOR_VERSION,
        "model_features": list(FEATURE_COLUMNS),
        "config": config,
        "splits": generate_data.split_ranges(config),
        "files": {
            rel: {
                "sha256": generate_data.sha256_file(target_dir / rel),
                "size_bytes": (target_dir / rel).stat().st_size,
            }
            for rel in generate_data.CSV_PATHS
        },
    }
    (target_dir / "metadata.json").write_text(
        json.dumps(metadata, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    return target_dir


def test_prepare_data_on_real_dataset(tmp_path: Path) -> None:
    """Validate end-to-end preparation on the immutable Lab 1 dataset."""
    out_dir = tmp_path / "prepared"
    manifest = prepare_data(data_dir=DEFAULT_DATA_DIR, output_dir=out_dir)

    expected_files = set(SPLIT_FILENAMES.values()) | {MANIFEST_FILENAME}
    actual_files = {p.name for p in out_dir.iterdir()}
    assert actual_files == expected_files

    assert manifest["feature_columns"] == list(FEATURE_COLUMNS)
    assert "image_id" not in manifest["feature_columns"]
    assert "date" not in manifest["feature_columns"]
    assert TARGET_COLUMN not in manifest["feature_columns"]

    expected_splits = {
        "train": (49_000, "2026-08-17", "2026-10-04", 49),
        "val_select": (7_000, "2026-10-05", "2026-10-11", 7),
        "val_cal": (7_000, "2026-10-12", "2026-10-18", 7),
        "test": (14_000, "2026-10-19", "2026-11-01", 14),
    }
    warmup_dates = {
        (date(2026, 8, 10) + timedelta(days=offset)).isoformat() for offset in range(7)
    }

    seen_dates: set[str] = set()
    prev_max_date: str | None = None
    seen_pairs: set[tuple[int, str]] = set()

    for split_name in SPLIT_ORDER:
        csv_path = out_dir / SPLIT_FILENAMES[split_name]
        raw_bytes = csv_path.read_bytes()
        assert b"\r\n" not in raw_bytes  # LF-only determinism across OSes

        assert generate_data.sha256_file(csv_path) == manifest["splits"][split_name]["sha256"]
        assert csv_path.stat().st_size == manifest["splits"][split_name]["size_bytes"]

        df = pd.read_csv(csv_path)
        assert list(df.columns) == list(OUTPUT_COLUMNS)
        assert not df.isna().any().any()

        exp_rows, exp_start, exp_end, exp_n_dates = expected_splits[split_name]
        assert len(df) == exp_rows
        assert df["date"].min() == exp_start
        assert df["date"].max() == exp_end
        assert df["date"].nunique() == exp_n_dates
        assert manifest["splits"][split_name]["n_rows"] == exp_rows

        split_date_set = set(df["date"].unique())
        assert split_date_set.isdisjoint(warmup_dates)
        assert split_date_set.isdisjoint(seen_dates)
        seen_dates |= split_date_set

        if prev_max_date is not None:
            assert prev_max_date < df["date"].min()
        prev_max_date = df["date"].max()

        for col in ("lag1", "lag2", "lag7", "mean7", "target_count"):
            assert (df[col] >= 0).all()
            assert df[col].map(math.isfinite).all()
        assert df["weekday"].between(0, 6).all()

        # Verify weekday matches actual calendar date on all unique dates.
        date_to_wd = df[["date", "weekday"]].drop_duplicates()
        assert len(date_to_wd) == exp_n_dates
        for d_str, wd in date_to_wd.itertuples(index=False):
            assert int(wd) == date.fromisoformat(d_str).weekday()

        # Verify zeros and real demand peaks are preserved (no clipping/dropping).
        assert (df["target_count"] == 0).sum() > 0
        if split_name == "train":
            assert int(df["target_count"].max()) >= 100

        pairs = set(zip(df["image_id"].tolist(), df["date"].tolist()))
        assert len(pairs) == len(df)
        assert pairs.isdisjoint(seen_pairs)
        seen_pairs |= pairs

    assert len(seen_pairs) == 77_000
    assert manifest["dataset_summary"]["warmup_rows_excluded"] == 7_000
    assert manifest["dataset_summary"]["prepared_rows_total"] == 77_000
    assert b"\r\n" not in (out_dir / MANIFEST_FILENAME).read_bytes()


def test_reproducibility_two_runs_byte_identical(tmp_path: Path) -> None:
    """Two consecutive runs (and re-run into existing dir) must be byte-identical."""
    out_run1 = tmp_path / "run1"
    out_run2 = tmp_path / "run2"

    prepare_data(data_dir=DEFAULT_DATA_DIR, output_dir=out_run1)
    prepare_data(data_dir=DEFAULT_DATA_DIR, output_dir=out_run2)

    all_filenames = list(SPLIT_FILENAMES.values()) + [MANIFEST_FILENAME]
    run1_hashes = {name: generate_data.sha256_file(out_run1 / name) for name in all_filenames}
    run2_hashes = {name: generate_data.sha256_file(out_run2 / name) for name in all_filenames}
    assert run1_hashes == run2_hashes

    for name in all_filenames:
        assert (out_run1 / name).read_bytes() == (out_run2 / name).read_bytes()

    # Re-running into an already populated output directory must succeed deterministically.
    prepare_data(data_dir=DEFAULT_DATA_DIR, output_dir=out_run1)
    rerun_hashes = {name: generate_data.sha256_file(out_run1 / name) for name in all_filenames}
    assert rerun_hashes == run1_hashes


def test_source_data_remains_untouched(tmp_path: Path) -> None:
    """Running the pipeline must never modify any file under ``data/``."""
    tracked = list(generate_data.CSV_PATHS) + ["metadata.json"]
    before = {rel: generate_data.sha256_file(DEFAULT_DATA_DIR / rel) for rel in tracked}

    prepare_data(data_dir=DEFAULT_DATA_DIR, output_dir=tmp_path / "prepared")

    after = {rel: generate_data.sha256_file(DEFAULT_DATA_DIR / rel) for rel in tracked}
    assert before == after


def test_atomic_failure_leaves_no_partial_outputs(tmp_path: Path) -> None:
    """Validation failure must neither create partial output nor corrupt prior output."""
    good_data = _build_mini_dataset(tmp_path / "good_data")
    bad_data = _build_mini_dataset(tmp_path / "bad_data")
    # Corrupt SHA-256 in bad_data
    features = bad_data / "processed/daily_features.csv"
    features.write_text(features.read_text(encoding="utf-8") + "\n", encoding="utf-8")

    # Case 1: output_dir does not exist yet
    missing_out = tmp_path / "never_created"
    with pytest.raises(DataValidationError, match="SHA-256 mismatch"):
        prepare_data(data_dir=bad_data, output_dir=missing_out)
    assert not missing_out.exists()
    assert not list(tmp_path.glob(".staging_*"))

    # Case 2: output_dir already has valid files -> must stay completely intact
    existing_out = tmp_path / "existing_out"
    prepare_data(data_dir=good_data, output_dir=existing_out)
    before_hashes = {
        p.name: generate_data.sha256_file(p) for p in existing_out.iterdir()
    }

    with pytest.raises(DataValidationError, match="SHA-256 mismatch"):
        prepare_data(data_dir=bad_data, output_dir=existing_out)

    after_hashes = {
        p.name: generate_data.sha256_file(p) for p in existing_out.iterdir()
    }
    assert before_hashes == after_hashes
    assert not list(tmp_path.glob(".staging_*"))
    assert not list(tmp_path.glob(".backup_*"))


def test_rejects_missing_required_column(tmp_path: Path) -> None:
    """Missing column in daily_features.csv must raise DataValidationError."""
    mini = _build_mini_dataset(tmp_path / "mini")
    feat_path = mini / "processed/daily_features.csv"
    df = pd.read_csv(feat_path, dtype=str, keep_default_na=False)
    df = df.drop(columns=["lag7"])
    df.to_csv(feat_path, index=False, lineterminator="\n")
    _refresh_metadata_hashes(mini)

    with pytest.raises(DataValidationError, match="Missing required columns"):
        prepare_data(data_dir=mini, output_dir=tmp_path / "out")


def test_rejects_duplicate_image_date(tmp_path: Path) -> None:
    """Duplicate (image_id, date) rows must raise DataValidationError."""
    mini = _build_mini_dataset(tmp_path / "mini")
    feat_path = mini / "processed/daily_features.csv"
    lines = feat_path.read_text(encoding="utf-8").splitlines()
    lines.append(lines[-1])
    feat_path.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    _refresh_metadata_hashes(mini)

    with pytest.raises(DataValidationError):
        prepare_data(data_dir=mini, output_dir=tmp_path / "out")


def test_rejects_invalid_weekday(tmp_path: Path) -> None:
    """Out-of-range or mismatched weekday must raise DataValidationError."""
    mini = _build_mini_dataset(tmp_path / "mini")
    feat_path = mini / "processed/daily_features.csv"
    df = pd.read_csv(feat_path, dtype=str, keep_default_na=False)
    df.loc[df.index[-1], "weekday"] = "9"
    df.to_csv(feat_path, index=False, lineterminator="\n")
    _refresh_metadata_hashes(mini)

    with pytest.raises(DataValidationError):
        prepare_data(data_dir=mini, output_dir=tmp_path / "out")


def test_rejects_nan_in_post_warmup_mean7(tmp_path: Path) -> None:
    """NaN in post-warmup mean7 must be caught even though float('nan') comparisons are False."""
    mini = _build_mini_dataset(tmp_path / "mini")
    feat_path = mini / "processed/daily_features.csv"
    df = pd.read_csv(feat_path, dtype=str, keep_default_na=False)
    post_warmup_idx = df.index[df["split"] == "train"][0]
    df.loc[post_warmup_idx, "mean7"] = "NaN"
    df.to_csv(feat_path, index=False, lineterminator="\n")
    _refresh_metadata_hashes(mini)

    with pytest.raises(DataValidationError, match="Non-finite"):
        prepare_data(data_dir=mini, output_dir=tmp_path / "out")


def test_rejects_negative_lag_and_corrupted_history(tmp_path: Path) -> None:
    """Negative lag or lag leaking current/future target_count must be rejected."""
    # Negative lag
    mini_neg = _build_mini_dataset(tmp_path / "mini_neg")
    feat_neg = mini_neg / "processed/daily_features.csv"
    df_neg = pd.read_csv(feat_neg, dtype=str, keep_default_na=False)
    idx = df_neg.index[df_neg["split"] == "train"][0]
    df_neg.loc[idx, "lag1"] = "-1"
    df_neg.to_csv(feat_neg, index=False, lineterminator="\n")
    _refresh_metadata_hashes(mini_neg)

    with pytest.raises(DataValidationError):
        prepare_data(data_dir=mini_neg, output_dir=tmp_path / "out_neg")

    # Corrupted lag1 leaking future/current value
    mini_leak = _build_mini_dataset(tmp_path / "mini_leak")
    feat_leak = mini_leak / "processed/daily_features.csv"
    df_leak = pd.read_csv(feat_leak, dtype=str, keep_default_na=False)
    idx_leak = df_leak.index[df_leak["split"] == "validation"][0]
    original_lag1 = int(df_leak.loc[idx_leak, "lag1"])
    df_leak.loc[idx_leak, "lag1"] = str(original_lag1 + 10)
    df_leak.to_csv(feat_leak, index=False, lineterminator="\n")
    _refresh_metadata_hashes(mini_leak)

    with pytest.raises(DataValidationError):
        prepare_data(data_dir=mini_leak, output_dir=tmp_path / "out_leak")


def test_rejects_target_count_mismatch(tmp_path: Path) -> None:
    """Discrepancy between target_count and raw/access_log.csv must be rejected."""
    mini = _build_mini_dataset(tmp_path / "mini")
    feat_path = mini / "processed/daily_features.csv"
    df = pd.read_csv(feat_path, dtype=str, keep_default_na=False)
    idx = df.index[df["split"] == "train"][0]
    df.loc[idx, "target_count"] = str(int(df.loc[idx, "target_count"]) + 5)
    df.to_csv(feat_path, index=False, lineterminator="\n")
    _refresh_metadata_hashes(mini)

    with pytest.raises(DataValidationError):
        prepare_data(data_dir=mini, output_dir=tmp_path / "out")


def test_temporal_non_leakage_invariance_under_future_mutation(tmp_path: Path) -> None:
    """Mutating demand on date d and dates > d must not alter features for date <= d."""
    days = 38
    start = date(2026, 8, 10)
    # Day 10 is the first day of val_select (38 - 28 = 10).
    pivot_day = 10
    pivot_date = (start + timedelta(days=pivot_day)).isoformat()
    next_date = (start + timedelta(days=pivot_day + 1)).isoformat()

    ds_base = _build_mini_dataset(tmp_path / "ds_base", days=days)
    # Inject large demand spikes on pivot_day and pivot_day + 1 (current & future days).
    extra = [(pivot_day, 1)] * 25 + [(pivot_day + 1, 1)] * 40
    ds_mutated = _build_mini_dataset(tmp_path / "ds_mutated", days=days, extra_events=extra)

    out_base = tmp_path / "out_base"
    out_mutated = tmp_path / "out_mutated"
    prepare_data(data_dir=ds_base, output_dir=out_base)
    prepare_data(data_dir=ds_mutated, output_dir=out_mutated)

    # Train splits (all days < pivot_day) must be 100% identical.
    assert (out_base / "train.csv").read_bytes() == (out_mutated / "train.csv").read_bytes()

    val_base = pd.read_csv(out_base / "val_select.csv")
    val_mut = pd.read_csv(out_mutated / "val_select.csv")

    row_base = val_base[(val_base["image_id"] == 1) & (val_base["date"] == pivot_date)].iloc[0]
    row_mut = val_mut[(val_mut["image_id"] == 1) & (val_mut["date"] == pivot_date)].iloc[0]

    # Target on pivot_date genuinely increased by +25.
    assert int(row_mut["target_count"]) == int(row_base["target_count"]) + 25

    # All 5 historical/calendar features on pivot_date must remain strictly unchanged.
    for col in FEATURE_COLUMNS:
        assert row_mut[col] == row_base[col], f"Feature '{col}' leaked current/future demand"

    # Next day's lag1 properly reflects pivot_date's +25 spike (strictly past-only).
    next_base = val_base[(val_base["image_id"] == 1) & (val_base["date"] == next_date)].iloc[0]
    next_mut = val_mut[(val_mut["image_id"] == 1) & (val_mut["date"] == next_date)].iloc[0]
    assert int(next_mut["lag1"]) == int(next_base["lag1"]) + 25


def test_cli_entrypoint(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """CLI entrypoint must run cleanly and emit valid JSON manifest."""
    mini = _build_mini_dataset(tmp_path / "mini")
    out_dir = tmp_path / "cli_out"
    main(["--data-dir", str(mini), "--output-dir", str(out_dir)])
    captured = capsys.readouterr()
    parsed = json.loads(captured.out)
    assert parsed["schema_version"] == "1.0"
    assert (out_dir / "train.csv").is_file()
    assert (out_dir / "val_select.csv").is_file()
    assert (out_dir / "val_cal.csv").is_file()
    assert (out_dir / "test.csv").is_file()
    assert (out_dir / MANIFEST_FILENAME).is_file()


def test_rejects_unsafe_output_directories(tmp_path: Path) -> None:
    """Unsafe --output-dir targets must be rejected before any filesystem changes."""
    mini_data = _build_mini_dataset(tmp_path / "workspace" / "data_copy")
    foreign_dir = tmp_path / "foreign_dir"
    foreign_dir.mkdir()
    foreign_file = foreign_dir / "important.txt"
    foreign_file.write_text("do not delete", encoding="utf-8")

    partial_no_manifest = tmp_path / "partial_no_manifest"
    partial_no_manifest.mkdir()
    (partial_no_manifest / "train.csv").write_text("not_owned\n", encoding="utf-8")

    unsafe_targets = [
        mini_data,
        mini_data / "processed" / "nested_out",
        mini_data.parent,
        REPO_ROOT,
        foreign_dir,
        partial_no_manifest,
    ]
    for target in unsafe_targets:
        with pytest.raises(DataValidationError):
            prepare_data(data_dir=mini_data, output_dir=target)

    # Foreign directory and source data copy remain completely untouched.
    assert foreign_file.read_text(encoding="utf-8") == "do not delete"
    assert not (mini_data / "processed" / "nested_out").exists()


def test_publish_swap_failure_restores_previous_artifacts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fault during staging->output swap after backup rename must roll back cleanly."""
    mini = _build_mini_dataset(tmp_path / "mini")
    out_dir = tmp_path / "prepared_out"
    prepare_data(data_dir=mini, output_dir=out_dir)

    before_hashes = {
        p.name: generate_data.sha256_file(p) for p in sorted(out_dir.iterdir())
    }
    assert len(before_hashes) == 5

    real_rename = Path.rename
    calls: list[tuple[str, str]] = []

    def fault_inject_rename(self: Path, target: Path) -> Path:
        target_path = Path(target)
        calls.append((self.name, target_path.name))
        if self.name.startswith(".staging_") and target_path.name == out_dir.name:
            raise OSError("simulated mid-swap failure")
        return real_rename(self, target_path)

    monkeypatch.setattr(Path, "rename", fault_inject_rename)

    with pytest.raises(OSError, match="simulated mid-swap failure"):
        prepare_data(data_dir=mini, output_dir=out_dir)

    # Confirm rename -> backup happened, staging -> output failed, and backup -> output restored.
    assert any(dst.startswith(".backup_") for _, dst in calls)
    assert any(src.startswith(".staging_") and dst == out_dir.name for src, dst in calls)
    assert any(src.startswith(".backup_") and dst == out_dir.name for src, dst in calls)

    assert out_dir.is_dir()
    after_hashes = {
        p.name: generate_data.sha256_file(p) for p in sorted(out_dir.iterdir())
    }
    assert after_hashes == before_hashes
    assert not list(tmp_path.glob(".staging_*"))
    assert not list(tmp_path.glob(".backup_*"))


def test_diagnoses_leftover_backup_after_crash(tmp_path: Path) -> None:
    """Missing output_dir with leftover .backup_* directory must raise clear diagnostic error."""
    mini = _build_mini_dataset(tmp_path / "mini")
    out_dir = tmp_path / "prepared_out"
    leftover = tmp_path / ".backup_prepared_out_deadbeef"
    leftover.mkdir()
    (leftover / "data_manifest.json").write_text("{}", encoding="utf-8")

    with pytest.raises(DataValidationError, match="leftover backup"):
        prepare_data(data_dir=mini, output_dir=out_dir)
    assert leftover.is_dir()
    assert not out_dir.exists()


def test_utc_normalization_at_calendar_day_boundary(tmp_path: Path) -> None:
    """Timezone-aware timestamps must be normalized to UTC before extracting calendar dates."""
    log_path = tmp_path / "access_log.csv"
    # Chronologically ordered in UTC:
    # 1) 2026-08-17T00:30:00+02:00 == 2026-08-16T22:30:00Z -> UTC date 2026-08-16
    # 2) 2026-08-16T23:59:59Z      == 2026-08-16T23:59:59Z -> UTC date 2026-08-16
    # 3) 2026-08-17T00:00:00Z      == 2026-08-17T00:00:00Z -> UTC date 2026-08-17
    # 4) 2026-08-16T23:30:00-02:00 == 2026-08-17T01:30:00Z -> UTC date 2026-08-17
    _write_csv(
        log_path,
        ["request_id", "timestamp", "image_id", "request_type", "status"],
        [
            (1, "2026-08-17T00:30:00+02:00", 1, "user", "success"),
            (2, "2026-08-16T23:59:59Z", 1, "user", "success"),
            (3, "2026-08-17T00:00:00Z", 1, "user", "success"),
            (4, "2026-08-16T23:30:00-02:00", 1, "user", "success"),
        ],
    )
    counts = _compute_daily_counts_from_log(
        log_path,
        n_images=1,
        start_date=date(2026, 8, 16),
        days=2,
        expected_requests=4,
    )
    assert counts[(1, date(2026, 8, 16))] == 2
    assert counts[(1, date(2026, 8, 17))] == 2

    # Naive timestamps without timezone info must still be rejected.
    naive_log = tmp_path / "naive_access_log.csv"
    _write_csv(
        naive_log,
        ["request_id", "timestamp", "image_id", "request_type", "status"],
        [(1, "2026-08-16T12:00:00", 1, "user", "success")],
    )
    with pytest.raises(DataValidationError, match="Timezone-naive"):
        _compute_daily_counts_from_log(
            naive_log,
            n_images=1,
            start_date=date(2026, 8, 16),
            days=2,
            expected_requests=1,
        )
