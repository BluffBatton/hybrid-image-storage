"""Feature extraction, verified ML forecasting, and idempotent oracle job preparation."""

from __future__ import annotations

import csv
import hashlib
import hmac
import json
import struct
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import psycopg

from backend.crypto_storage import sha256_bytes, verify_sha256
from backend.db.queries import (
    _first_full_utc_observation_date,
    build_live_ml_features,
    compute_oracle_idempotency_key,
    enqueue_oracle_job,
    ensure_utc_datetime,
    get_image,
    get_ml_forecast,
    get_plan_item_for_forecast,
    normalize_eth_address,
    normalize_sha256_hex,
    normalize_uint256,
    save_ml_forecast,
)
from ml.calibration import assign_stratum_ids
from ml.config import (
    DEFAULT_ARTIFACTS_DIR,
    DEFAULT_TRUSTED_MANIFEST_PATH,
    REPO_ROOT,
)
from ml.inference import DemandForecaster, SHAP_ADDITIVITY_TOL
from oracle.reports import (
    ALLOWED_DECISION_SOURCES,
    ALLOWED_MODES,
    OracleReportError,
    build_input_payload,
    build_report_payload,
    canonical_json_bytes,
    date_to_utc_period_bounds,
    resolve_safe_artifact_path,
    validate_safe_deployment_id,
    write_immutable_artifacts,
)

DEFAULT_DATASET_FEATURES_CSV = REPO_ROOT / "data" / "processed" / "daily_features.csv"
DEFAULT_ORACLE_ARTIFACTS_DIR = REPO_ROOT / "runtime" / "oracle"
VAL_SELECT_START = "2026-10-05"
VAL_SELECT_END = "2026-10-11"
EXPECTED_PRODUCTION_MODEL_SHA256 = (
    "d63a60414b0cea5ca2d82f23e13b227db1650fff9e90baefd6f2ddd6f8d07abc"
)


class OraclePreparationError(RuntimeError):
    """Raised when feature extraction, model verification, or job preparation fails."""


class OracleDecisionConflictError(OraclePreparationError):
    """Raised when a repeat request conflicts with an already-persisted caching decision."""


def _advisory_lock_key(namespace: str, value: str) -> int:
    digest = hashlib.sha256(f"{namespace}:{value}".encode("utf-8")).digest()
    return int(struct.unpack(">q", digest[:8])[0])


def _format_stored_artifact_path(path: Path) -> str:
    resolved = path.resolve()
    repo_resolved = REPO_ROOT.resolve()
    if resolved.is_relative_to(repo_resolved):
        return resolved.relative_to(repo_resolved).as_posix()
    return str(resolved)


@dataclass(frozen=True)
class PreparedForecastJob:
    job: dict[str, Any]
    forecast: dict[str, Any]
    created: bool
    input_payload: dict[str, Any]
    input_bytes: bytes
    input_data_hash_hex: str
    report_payload: dict[str, Any]
    report_bytes: bytes
    report_hash_hex: str


def load_verified_oracle_forecaster(
    *,
    artifacts_dir: Path = DEFAULT_ARTIFACTS_DIR,
    trusted_manifest_path: Path = DEFAULT_TRUSTED_MANIFEST_PATH,
    expected_model_sha256: str | None = EXPECTED_PRODUCTION_MODEL_SHA256,
) -> DemandForecaster:
    """Load the frozen LightGBM lgbm_11 forecaster strictly via ml/persistence.py SHA-256 checks."""
    forecaster = DemandForecaster.from_trusted_artifacts(
        artifacts_dir=artifacts_dir,
        trusted_manifest_path=trusted_manifest_path,
    )
    if expected_model_sha256 is not None:
        expected_clean = normalize_sha256_hex(expected_model_sha256, "expected_model_sha256")
        if forecaster.model_sha256 != expected_clean:
            raise OraclePreparationError(
                f"Loaded model SHA-256 ({forecaster.model_sha256}) does not match "
                f"expected production model ({expected_clean})"
            )
    return forecaster


def extract_synthetic_demo_features(
    *,
    dataset_image_id: int,
    forecast_date: date,
    features_csv_path: Path = DEFAULT_DATASET_FEATURES_CSV,
    require_val_select: bool = True,
) -> dict[str, Any]:
    """Read past-only 5 features for (dataset_image_id, forecast_date) from immutable Lab 1 CSV.

    Strictly excludes target_count. When require_val_select=True (default for LAB3-07 demo),
    enforces that forecast_date falls inside VAL_SELECT (2026-10-05..2026-10-11) and never
    touches TEST.
    """
    if isinstance(dataset_image_id, bool) or not (1 <= int(dataset_image_id) <= 1000):
        raise OraclePreparationError("dataset_image_id must be an integer in [1, 1000]")
    if isinstance(forecast_date, datetime) or not isinstance(forecast_date, date):
        raise OraclePreparationError("forecast_date must be a datetime.date")
    date_iso = forecast_date.isoformat()

    if require_val_select and not (VAL_SELECT_START <= date_iso <= VAL_SELECT_END):
        raise OraclePreparationError(
            f"synthetic_demo forecast_date {date_iso} must be inside VAL_SELECT "
            f"[{VAL_SELECT_START}, {VAL_SELECT_END}] to keep TEST untouched"
        )
    if not features_csv_path.is_file():
        raise OraclePreparationError(f"Lab 1 daily_features.csv not found: {features_csv_path}")

    with features_csv_path.open("r", encoding="utf-8", newline="") as stream:
        for row in csv.DictReader(stream):
            if int(row["image_id"]) == int(dataset_image_id) and row["date"] == date_iso:
                if row["split"] == "warmup" or any(
                    row[col] == "" for col in ("lag1", "lag2", "lag7", "mean7")
                ):
                    raise OraclePreparationError(
                        f"Dataset row ({dataset_image_id}, {date_iso}) lacks completed history"
                    )
                if require_val_select and row["split"] != "validation":
                    raise OraclePreparationError(
                        f"Expected validation split for VAL_SELECT row, got '{row['split']}'"
                    )
                return {
                    "features": {
                        "lag1": int(row["lag1"]),
                        "lag2": int(row["lag2"]),
                        "lag7": int(row["lag7"]),
                        "mean7": float(row["mean7"]),
                        "weekday": int(row["weekday"]),
                    },
                    "split": row["split"],
                    "feature_source": "synthetic_demo_dataset",
                }

    raise OraclePreparationError(
        f"No row found in {features_csv_path.name} for dataset_image_id={dataset_image_id}, date={date_iso}"
    )


def _deterministic_live_history_metadata(
    *,
    registered_at: datetime,
    forecast_date: date,
) -> dict[str, Any]:
    """Compute live_runtime cold-start/window metadata purely from image registration & date (no access_log)."""
    reg_utc = ensure_utc_datetime(registered_at, "registered_at")
    first_full_observed_date, _ = _first_full_utc_observation_date(reg_utc)
    window_dates = [forecast_date - timedelta(days=offset) for offset in range(7, 0, -1)]
    missing_history_dates = [d.isoformat() for d in window_dates if d < first_full_observed_date]
    available_history_days = 7 - len(missing_history_dates)
    has_full_7d_history = available_history_days == 7
    return {
        "availableHistoryDays": available_history_days,
        "hasFull7dHistory": has_full_7d_history,
        "isColdStart": not has_full_7d_history,
        "missingHistoryDates": missing_history_dates,
        "firstFullObservedDate": first_full_observed_date.isoformat(),
    }


def _build_frozen_prediction_from_row(
    fc_row: Mapping[str, Any],
    *,
    forecaster: DemandForecaster,
    expected_stratum: str | None = None,
) -> dict[str, Any]:
    """Build exact prediction_result dict strictly from persisted ml_forecasts row and verify against model."""
    features = dict(fc_row["features_json"])
    raw_pred = float(fc_row["raw_prediction"])
    pred_count = float(fc_row["predicted_count"])
    low = float(fc_row["interval_low"])
    high = float(fc_row["interval_high"])
    nom_cov = float(fc_row["nominal_coverage"])
    clipped = bool(fc_row["clipped_to_zero"])
    base_val = float(fc_row["base_value"])
    shap_contribs = [dict(c) for c in fc_row["shap_values_json"]]
    add_err = abs(base_val + sum(float(c["shap_value"]) for c in shap_contribs) - raw_pred)
    if add_err >= SHAP_ADDITIVITY_TOL:
        raise OraclePreparationError(
            f"Persisted forecast #{fc_row['forecast_id']} SHAP additivity error {add_err:.3e} exceeds tolerance"
        )

    derived_stratum = str(assign_stratum_ids([pred_count])[0])
    if expected_stratum is not None and str(expected_stratum) != derived_stratum:
        raise OraclePreparationError(
            f"Persisted forecast #{fc_row['forecast_id']} stratum mismatch: "
            f"stored={expected_stratum!r} != derived={derived_stratum!r}"
        )

    # Verify stored outputs against the verified model using ONLY the frozen saved features
    # (never re-reading access_log and never replacing stored values).
    verified_pred = forecaster.predict_one(features, include_interval=True, include_shap=True)
    if (
        abs(raw_pred - float(verified_pred["raw_prediction"])) > 1e-9
        or abs(pred_count - float(verified_pred["prediction"])) > 1e-9
        or abs(low - float(verified_pred["lower"])) > 1e-9
        or abs(high - float(verified_pred["upper"])) > 1e-9
        or abs(nom_cov - float(verified_pred["nominal_coverage"])) > 1e-12
        or str(verified_pred["stratum"]) != derived_stratum
        or abs(base_val - float(verified_pred["shap_base_value"])) > 1e-9
    ):
        raise OraclePreparationError(
            f"Persisted forecast #{fc_row['forecast_id']} inference outputs disagree with verified model"
        )
    for stored_c, model_c in zip(shap_contribs, verified_pred["shap_contributions"], strict=True):
        if (
            str(stored_c.get("feature")) != str(model_c["feature"])
            or abs(float(stored_c["shap_value"]) - float(model_c["shap_value"])) > 1e-9
        ):
            raise OraclePreparationError(
                f"Persisted forecast #{fc_row['forecast_id']} SHAP values disagree with verified model"
            )

    return {
        "model_id": forecaster.model_id,
        "config_id": forecaster.config_id,
        "model_sha256": str(fc_row["model_sha256"]),
        "raw_prediction": raw_pred,
        "prediction": pred_count,
        "lower": low,
        "upper": high,
        "nominal_coverage": nom_cov,
        "stratum": derived_stratum,
        "clipped_to_zero": clipped,
        "shap_base_value": base_val,
        "shap_additivity_error": add_err,
        "shap_contributions": shap_contribs,
    }


def prepare_forecast_and_enqueue_job(
    conn: psycopg.Connection,
    *,
    forecaster: DemandForecaster,
    chain_id: int,
    deployment_id: str,
    image_registry_address: str,
    audit_registry_address: str,
    onchain_image_id: int,
    mode: str,
    forecast_date: date,
    should_cache: bool,
    decision_source: str,
    dataset_image_id: int | None = None,
    now: datetime | None = None,
    max_attempts: int = 5,
    features_csv_path: Path = DEFAULT_DATASET_FEATURES_CSV,
    require_val_select_for_demo: bool = True,
    oracle_artifacts_dir: Path = DEFAULT_ORACLE_ARTIFACTS_DIR,
    artifact_writer_fn: Callable[..., tuple[Path, Path]] | None = None,
    existing_forecast_id: int | None = None,
    existing_forecast_stratum: str | None = None,
    existing_history_metadata: Mapping[str, Any] | None = None,
    expected_model_sha256: str | None = EXPECTED_PRODUCTION_MODEL_SHA256,
) -> PreparedForecastJob:
    """Prepare features, run or reuse verified DemandForecaster output, and idempotently enqueue oracle_job.

    Enforces:
    - Forecaster SHA-256 verification on all supported paths against ``expected_model_sha256``.
    - Explicit bool ``should_cache`` + ``decision_source`` ('cache_planner' or 'operator_demo').
    - When ``existing_forecast_id`` is provided, reads the EXACT persisted ``ml_forecasts`` row
      BEFORE touching ``access_log`` or re-running feature extraction, verifies it against the
      verified model on those frozen features, and refuses silent substitution with an earlier
      ``oracle_jobs.forecast_id``.
    - Full idempotency for identical requests and explicit ``OracleDecisionConflictError`` on conflicts.
    """
    cid = normalize_uint256(chain_id, "chain_id")
    dep = validate_safe_deployment_id(deployment_id)
    img_reg = normalize_eth_address(image_registry_address, "image_registry_address")
    audit_reg = normalize_eth_address(audit_registry_address, "audit_registry_address")
    img_id = normalize_uint256(onchain_image_id, "onchain_image_id")

    if not isinstance(forecaster, DemandForecaster):
        raise OraclePreparationError(
            f"forecaster must be a verified DemandForecaster instance, got {type(forecaster).__name__}"
        )
    actual_model_sha = normalize_sha256_hex(forecaster.model_sha256, "forecaster.model_sha256")
    if expected_model_sha256 is not None:
        expected_clean = normalize_sha256_hex(expected_model_sha256, "expected_model_sha256")
        if not hmac.compare_digest(actual_model_sha.lower(), expected_clean.lower()):
            raise OraclePreparationError(
                f"Forecaster model SHA-256 ({actual_model_sha}) does not match expected production model ({expected_clean})"
            )

    if mode not in ALLOWED_MODES:
        raise OraclePreparationError(f"Unsupported mode '{mode}'")
    if not isinstance(should_cache, bool):
        raise OraclePreparationError(
            "should_cache must be an explicit bool; refusing to silently coerce None to False"
        )
    if decision_source not in ALLOWED_DECISION_SOURCES:
        raise OraclePreparationError(
            f"decision_source must be one of {sorted(ALLOWED_DECISION_SOURCES)}, got {decision_source!r}"
        )

    image_row = get_image(
        conn,
        chain_id=cid,
        deployment_id=dep,
        registry_address=img_reg,
        image_id=img_id,
    )
    if image_row is None:
        raise OraclePreparationError(
            f"Image {img_id} is not registered in PostgreSQL catalog for scope ({cid}, {dep}, {img_reg})"
        )

    period_start_dt, period_end_dt, _, _ = date_to_utc_period_bounds(forecast_date)
    requested_forecast_id: int | None = int(existing_forecast_id) if existing_forecast_id is not None else None
    reused_forecast_row: dict[str, Any] | None = None
    history_metadata: dict[str, Any] | None = None

    if requested_forecast_id is not None:
        # Read the EXACT frozen ml_forecasts row FIRST — NEVER recompute features from current access_log!
        fc_row = get_ml_forecast(
            conn,
            forecast_id=requested_forecast_id,
            chain_id=cid,
            deployment_id=dep,
            registry_address=img_reg,
        )
        if fc_row is None:
            raise OraclePreparationError(
                f"Specified existing_forecast_id={requested_forecast_id} not found in scope "
                f"({cid}, {dep}, {img_reg})"
            )
        if (
            int(fc_row["image_id"]) != img_id
            or str(fc_row["model_sha256"]) != actual_model_sha
            or fc_row["forecast_date"] != forecast_date
            or fc_row["period_start"] != period_start_dt
            or fc_row["period_end"] != period_end_dt
            or str(fc_row["mode"]) != mode
        ):
            raise OraclePreparationError(
                f"existing_forecast_id={requested_forecast_id} metadata does not match requested "
                "scope/image/model/date/mode"
            )
        if fc_row["should_cache"] is None:
            raise OraclePreparationError(
                f"existing_forecast_id={requested_forecast_id} has should_cache=NULL; "
                "Cache Planner must record an explicit bool decision before publication"
            )
        if bool(fc_row["should_cache"]) != should_cache:
            raise OracleDecisionConflictError(
                f"existing_forecast_id={requested_forecast_id} recorded should_cache={fc_row['should_cache']} "
                f"which conflicts with requested should_cache={should_cache}"
            )

        if mode == "synthetic_demo":
            resolved_ds_id = fc_row["dataset_image_id"]
            if resolved_ds_id is None:
                raise OraclePreparationError(
                    f"existing_forecast_id={requested_forecast_id} missing dataset_image_id in synthetic_demo"
                )
            if dataset_image_id is not None and int(dataset_image_id) != int(resolved_ds_id):
                raise OraclePreparationError(
                    f"dataset_image_id={dataset_image_id} does not match saved forecast ({resolved_ds_id})"
                )
            if image_row["dataset_image_id"] != int(resolved_ds_id):
                raise OraclePreparationError(
                    f"dataset_image_id={resolved_ds_id} does not match catalog mapping "
                    f"({image_row['dataset_image_id']}) for on-chain image_id={img_id}"
                )
        else:
            if dataset_image_id is not None or fc_row["dataset_image_id"] is not None:
                raise OraclePreparationError("live_runtime must not set dataset_image_id")
            resolved_ds_id = None

        features = dict(fc_row["features_json"])
        feature_source = str(fc_row["feature_source"])

        plan_item = (
            get_plan_item_for_forecast(
                conn,
                chain_id=cid,
                deployment_id=dep,
                registry_address=img_reg,
                forecast_id=requested_forecast_id,
            )
            if (existing_forecast_stratum is None or (mode == "live_runtime" and existing_history_metadata is None))
            else None
        )
        resolved_stratum = existing_forecast_stratum or (
            str(plan_item["stratum"]) if (plan_item and plan_item.get("stratum") is not None) else None
        )

        if mode == "live_runtime":
            if existing_history_metadata is not None:
                history_metadata = dict(existing_history_metadata)
            elif plan_item is not None and isinstance(plan_item.get("history_metadata"), Mapping):
                history_metadata = dict(plan_item["history_metadata"])
            else:
                history_metadata = _deterministic_live_history_metadata(
                    registered_at=image_row["registered_at"],
                    forecast_date=forecast_date,
                )
            expected_cold_start = feature_source == "live_runtime_cold_start"
            if bool(history_metadata.get("isColdStart")) != expected_cold_start:
                raise OraclePreparationError(
                    f"Persisted forecast #{requested_forecast_id} feature_source={feature_source!r} "
                    f"disagrees with historyMetadata.isColdStart={history_metadata.get('isColdStart')!r}"
                )

        pred_result = _build_frozen_prediction_from_row(
            fc_row,
            forecaster=forecaster,
            expected_stratum=resolved_stratum,
        )
        reused_forecast_row = fc_row
    else:
        if mode == "live_runtime":
            if dataset_image_id is not None:
                raise OraclePreparationError("live_runtime must not pass dataset_image_id")
            feature_info = build_live_ml_features(
                conn,
                chain_id=cid,
                deployment_id=dep,
                registry_address=img_reg,
                image_id=img_id,
                forecast_date=forecast_date,
                now=now,
            )
            features = feature_info["features"]
            feature_source = feature_info["feature_source"]
            history_metadata = {
                "availableHistoryDays": feature_info["available_history_days"],
                "hasFull7dHistory": feature_info["has_full_7d_history"],
                "isColdStart": feature_info["is_cold_start"],
                "missingHistoryDates": feature_info["missing_history_dates"],
                "firstFullObservedDate": feature_info["first_full_observed_date"].isoformat(),
            }
            resolved_ds_id = None
        else:
            resolved_ds_id = dataset_image_id if dataset_image_id is not None else image_row["dataset_image_id"]
            if resolved_ds_id is None:
                raise OraclePreparationError(
                    f"synthetic_demo requires dataset_image_id mapped in images table for image_id={img_id}"
                )
            if image_row["dataset_image_id"] != int(resolved_ds_id):
                raise OraclePreparationError(
                    f"dataset_image_id={resolved_ds_id} does not match catalog mapping "
                    f"({image_row['dataset_image_id']}) for on-chain image_id={img_id}"
                )
            demo_info = extract_synthetic_demo_features(
                dataset_image_id=int(resolved_ds_id),
                forecast_date=forecast_date,
                features_csv_path=features_csv_path,
                require_val_select=require_val_select_for_demo,
            )
            features = demo_info["features"]
            feature_source = demo_info["feature_source"]

        # Run real verified DemandForecaster (LightGBM lgbm_11 + VAL_CAL interval + native TreeSHAP).
        pred_result = forecaster.predict_one(
            features,
            include_interval=True,
            include_shap=True,
        )

    # Build canonical input JSON and hash its exact bytes BEFORE persisting.
    input_payload = build_input_payload(
        chain_id=cid,
        deployment_id=dep,
        image_registry_address=img_reg,
        audit_registry_address=audit_reg,
        onchain_image_id=img_id,
        mode=mode,
        feature_source=feature_source,
        forecast_date=forecast_date,
        features=features,
        dataset_image_id=resolved_ds_id,
        history_metadata=history_metadata,
    )
    input_bytes = canonical_json_bytes(input_payload)
    input_data_hash_hex = sha256_bytes(input_bytes).hex()

    report_payload = build_report_payload(
        input_payload=input_payload,
        input_data_hash_hex=input_data_hash_hex,
        model_id=forecaster.model_id,
        config_id=forecaster.config_id,
        algorithm=forecaster.algorithm,
        model_sha256=actual_model_sha,
        prediction_result=pred_result,
        should_cache=should_cache,
        decision_source=decision_source,
    )
    report_bytes = canonical_json_bytes(report_payload)
    report_hash_hex = sha256_bytes(report_bytes).hex()

    idem_key = compute_oracle_idempotency_key(
        chain_id=cid,
        deployment_id=dep,
        audit_registry_address=audit_reg,
        image_id=img_id,
        model_sha256=actual_model_sha,
        period_start=period_start_dt,
        period_end=period_end_dt,
        input_data_hash=input_data_hash_hex,
    )

    # Serialize concurrent request_audit calls for the exact same idempotency_key within PostgreSQL
    # so duplicate ml_forecasts rows cannot be created and immutable artifacts are committed first.
    lock_id = _advisory_lock_key("oracle_enqueue", idem_key)
    with conn.cursor() as cur:
        cur.execute("SELECT pg_advisory_xact_lock(%s)", (lock_id,))
        cur.execute("SELECT * FROM oracle_jobs WHERE idempotency_key = %s", (idem_key,))
        existing_job_raw = cur.fetchone()

    if existing_job_raw is not None:
        job_forecast_id = int(existing_job_raw["forecast_id"])
        if requested_forecast_id is not None and requested_forecast_id != job_forecast_id:
            raise OracleDecisionConflictError(
                f"Existing oracle job #{existing_job_raw['job_id']} for idempotency_key {idem_key[:16]}... "
                f"is bound to forecast_id={job_forecast_id}; refusing to silently substitute "
                f"requested existing_forecast_id={requested_forecast_id}"
            )
        existing_fc = get_ml_forecast(
            conn,
            forecast_id=job_forecast_id,
            chain_id=cid,
            deployment_id=dep,
            registry_address=img_reg,
        )
        if existing_fc is None:
            raise OraclePreparationError(
                f"Existing oracle job {existing_job_raw['job_id']} references missing forecast {job_forecast_id}"
            )

        # Load and strictly verify persisted canonical artifacts (never silently mask a conflicting decision).
        stem = idem_key[:24]
        in_path = resolve_safe_artifact_path(
            oracle_artifacts_dir,
            stored_path=existing_job_raw["input_path"],
            chain_id=cid,
            deployment_id=dep,
            default_filename=f"input_{stem}.json",
            repo_root=REPO_ROOT,
        )
        rep_path = resolve_safe_artifact_path(
            oracle_artifacts_dir,
            stored_path=existing_job_raw["report_path"],
            chain_id=cid,
            deployment_id=dep,
            default_filename=f"report_{stem}.json",
            repo_root=REPO_ROOT,
        )
        if not in_path.is_file() or not rep_path.is_file():
            raise OracleReportError(
                f"Existing oracle job #{existing_job_raw['job_id']} is missing immutable on-disk "
                f"artifacts ({in_path.name}, {rep_path.name}); refusing approximate reconstruction"
            )
        persisted_in_bytes = in_path.read_bytes()
        persisted_rep_bytes = rep_path.read_bytes()
        if not verify_sha256(persisted_in_bytes, bytes.fromhex(str(existing_job_raw["input_data_hash"]))):
            raise OracleReportError("Persisted input JSON SHA-256 does not match oracle_jobs.input_data_hash")
        persisted_rep_hash = sha256_bytes(persisted_rep_bytes).hex()
        if existing_job_raw["report_hash"] is not None and persisted_rep_hash != str(existing_job_raw["report_hash"]):
            raise OracleReportError("Persisted report JSON SHA-256 does not match oracle_jobs.report_hash")

        persisted_in_payload = json.loads(persisted_in_bytes.decode("utf-8"))
        persisted_rep_payload = json.loads(persisted_rep_bytes.decode("utf-8"))
        persisted_dec = persisted_rep_payload.get("cachingDecision")
        if not isinstance(persisted_dec, dict):
            raise OracleReportError("Persisted report JSON is missing cachingDecision object")
        persisted_should_cache = persisted_dec.get("shouldCache")
        persisted_source = persisted_dec.get("decisionSource")

        if (
            persisted_should_cache != should_cache
            or persisted_source != decision_source
            or existing_fc["should_cache"] != should_cache
        ):
            raise OracleDecisionConflictError(
                f"Immutable oracle job #{existing_job_raw['job_id']} already exists for idempotency_key "
                f"{idem_key[:16]}... with should_cache={persisted_should_cache}, "
                f"decision_source={persisted_source!r}; refusing conflicting repeat request "
                f"(should_cache={should_cache}, decision_source={decision_source!r})"
            )

        enqueued = enqueue_oracle_job(
            conn,
            chain_id=cid,
            deployment_id=dep,
            audit_registry_address=audit_reg,
            idempotency_key=idem_key,
            forecast_id=job_forecast_id,
            image_id=img_id,
            model_sha256=actual_model_sha,
            input_data_hash=input_data_hash_hex,
            max_attempts=max_attempts,
            report_hash=persisted_rep_hash,
            input_path=_format_stored_artifact_path(in_path),
            report_path=_format_stored_artifact_path(rep_path),
        )
        return PreparedForecastJob(
            job=enqueued["job"],
            forecast=existing_fc,
            created=False,
            input_payload=persisted_in_payload,
            input_bytes=persisted_in_bytes,
            input_data_hash_hex=str(existing_job_raw["input_data_hash"]),
            report_payload=persisted_rep_payload,
            report_bytes=persisted_rep_bytes,
            report_hash_hex=persisted_rep_hash,
        )

    # Atomically persist immutable canonical input/report bytes BEFORE inserting/committing DB rows.
    # If saving files fails, the surrounding DB transaction rolls back so no orphan job becomes claimable.
    writer = artifact_writer_fn or write_immutable_artifacts
    saved_in_path, saved_rep_path = writer(
        oracle_artifacts_dir,
        chain_id=cid,
        deployment_id=dep,
        idempotency_key=idem_key,
        input_bytes=input_bytes,
        report_bytes=report_bytes,
    )

    if reused_forecast_row is not None:
        forecast_row = reused_forecast_row
    else:
        forecast_row = save_ml_forecast(
            conn,
            chain_id=cid,
            deployment_id=dep,
            registry_address=img_reg,
            image_id=img_id,
            model_sha256=actual_model_sha,
            forecast_date=forecast_date,
            period_start=period_start_dt,
            period_end=period_end_dt,
            mode=mode,
            feature_source=feature_source,
            dataset_image_id=resolved_ds_id,
            features=features,
            raw_prediction=float(pred_result["raw_prediction"]),
            predicted_count=float(pred_result["prediction"]),
            interval_low=float(pred_result["lower"]),
            interval_high=float(pred_result["upper"]),
            nominal_coverage=float(pred_result["nominal_coverage"]),
            clipped_to_zero=bool(pred_result["clipped_to_zero"]),
            shap_values=pred_result["shap_contributions"],
            base_value=float(pred_result["shap_base_value"]),
            should_cache=should_cache,
        )

    enqueued = enqueue_oracle_job(
        conn,
        chain_id=cid,
        deployment_id=dep,
        audit_registry_address=audit_reg,
        idempotency_key=idem_key,
        forecast_id=int(forecast_row["forecast_id"]),
        image_id=img_id,
        model_sha256=forecaster.model_sha256,
        input_data_hash=input_data_hash_hex,
        max_attempts=max_attempts,
        report_hash=report_hash_hex,
        input_path=_format_stored_artifact_path(saved_in_path),
        report_path=_format_stored_artifact_path(saved_rep_path),
    )
    return PreparedForecastJob(
        job=enqueued["job"],
        forecast=forecast_row,
        created=bool(enqueued["created"]),
        input_payload=input_payload,
        input_bytes=input_bytes,
        input_data_hash_hex=input_data_hash_hex,
        report_payload=report_payload,
        report_bytes=report_bytes,
        report_hash_hex=report_hash_hex,
    )
