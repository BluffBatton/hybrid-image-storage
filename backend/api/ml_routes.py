"""ML model comparison, persisted predictions, and verified DemandForecaster + TreeSHAP routes (LAB3-09C)."""

from __future__ import annotations

import csv
import hmac
import json
import logging
from collections.abc import Callable
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, Depends, Query, status

from backend.api.auth import AuthenticatedPrincipal
from backend.api.config import ApiConfig
from backend.api.images import ImageApiError
from backend.api.schemas import (
    VALIDATION_ERROR_DOC,
    ErrorResponse,
    ForecastListResponse,
    ForecastResponse,
    JS_SAFE_INTEGER,
    MlModelsResponse,
    ModelComparisonItem,
    PredictRequest,
    ShapContributionResponse,
)
from backend.db import (
    UINT256_MAX,
    QueryValidationError,
    build_live_ml_features,
    get_connection,
    get_image,
    save_ml_forecast,
)
from backend.db.queries import _normalize_rows, ensure_utc_date, normalize_uint256
from ml.calibration import assign_stratum_ids
from ml.inference import DemandForecaster, FeatureValidationError, SHAP_ADDITIVITY_TOL, validate_feature_record
from oracle.preparation import (
    EXPECTED_PRODUCTION_MODEL_SHA256,
    OraclePreparationError,
    extract_synthetic_demo_features,
)
from oracle.reports import date_to_utc_period_bounds, model_sha256_to_bytes32

LOGGER = logging.getLogger("hybrid_storage.api.ml")


def _optional_int(raw: str | None) -> int | None:
    if raw is None or not str(raw).strip():
        return None
    return int(float(str(raw).strip()))


def _optional_str(raw: str | None) -> str | None:
    if raw is None or not str(raw).strip():
        return None
    return str(raw).strip()


def _load_models_comparison_from_artifacts(state: Any) -> MlModelsResponse:
    """Read actual metrics, timings, sizes, and selection provenance strictly from frozen ML artifacts."""
    config: ApiConfig = state.config
    artifacts_dir: Path = config.artifacts_dir
    comparison_csv = artifacts_dir / "model_comparison.csv"
    model_manifest_path = artifacts_dir / "model_manifest.json"
    trusted_path = config.trusted_manifest_path

    if not comparison_csv.is_file() or not model_manifest_path.is_file() or not trusted_path.is_file():
        raise ImageApiError(
            "ML evaluation artifacts are unavailable on server",
            code="ml_artifacts_unavailable",
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        )

    try:
        trusted = json.loads(trusted_path.read_text(encoding="utf-8"))
        manifest = json.loads(model_manifest_path.read_text(encoding="utf-8"))
        rows: list[ModelComparisonItem] = []
        selected_model_id = str(trusted["model_id"])
        selected_config_id = str(trusted["config_id"])
        selected_algorithm = str(trusted["algorithm"])
        selected_sha256 = str(trusted["model_sha256"]).lower()

        with comparison_csv.open("r", encoding="utf-8", newline="") as fh:
            for row in csv.DictReader(fh):
                mid = str(row["model_id"]).strip()
                rows.append(
                    ModelComparisonItem(
                        model_id=mid,
                        algorithm=str(row["algorithm"]).strip(),
                        config_id=str(row["config_id"]).strip(),
                        is_selected_production=(mid == selected_model_id),
                        val_select_mae=float(row["val_select_mae"]),
                        val_select_rmse=float(row["val_select_rmse"]),
                        val_select_wape=float(row["val_select_wape"]),
                        val_cal_mae=float(row["val_cal_mae"]),
                        val_cal_rmse=float(row["val_cal_rmse"]),
                        val_cal_wape=float(row["val_cal_wape"]),
                        test_mae=float(row["test_mae"]),
                        test_mae_ci95_low=float(row["test_mae_ci95_low"]),
                        test_mae_ci95_high=float(row["test_mae_ci95_high"]),
                        test_rmse=float(row["test_rmse"]),
                        test_rmse_ci95_low=float(row["test_rmse_ci95_low"]),
                        test_rmse_ci95_high=float(row["test_rmse_ci95_high"]),
                        test_wape=float(row["test_wape"]),
                        test_wape_ci95_low=float(row["test_wape_ci95_low"]),
                        test_wape_ci95_high=float(row["test_wape_ci95_high"]),
                        test_mae_improvement_vs_baseline_pct=float(
                            row["test_mae_improvement_vs_baseline_pct"]
                        ),
                        test_picp_pct=float(row["test_picp_pct"]),
                        test_mpiw=float(row["test_mpiw"]),
                        train_time_sec=float(row["train_time_sec_incl_val_pred"]),
                        single_inference_mean_ms=float(row["single_inference_mean_ms"]),
                        batch_1000_inference_mean_sec=float(row["batch_1000_inference_mean_sec"]),
                        artifact_size_bytes=_optional_int(row.get("artifact_size_bytes")),
                        model_sha256=_optional_str(row.get("model_sha256")),
                    )
                )
    except Exception as exc:
        LOGGER.warning("Failed to parse ML comparison artifacts: %s", type(exc).__name__)
        raise ImageApiError(
            "Unable to load verified ML evaluation artifacts",
            code="ml_artifacts_corrupted",
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        ) from exc

    is_registered: bool | None = None
    ctx = state.deployment_ctx
    if ctx is not None:
        try:
            model_b32 = model_sha256_to_bytes32(selected_sha256)
            is_registered = bool(ctx.cache_audit_registry.functions.isModelRegistered(model_b32).call())
        except Exception:
            is_registered = None

    methodology = {
        "split_strategy": "chronological_panel_split_no_leakage",
        "selection_split": "VAL_SELECT (2026-10-05..2026-10-11, primary metric: MAE)",
        "calibration_split": "VAL_CAL (2026-10-12..2026-10-18, stratified split-residual 80% nominal interval)",
        "final_evaluation_split": "TEST (2026-10-19..2026-11-01, single-pass, 14-day day-block bootstrap 95% CI)",
        "feature_columns": list(trusted.get("feature_columns", [])),
        "seed": int(manifest.get("seed", 42)),
        "baseline_outperformed": bool(manifest.get("baseline_outperformed", True)),
        "selected_model_id": selected_model_id,
    }

    return MlModelsResponse(
        selected_model_id=selected_model_id,
        selected_config_id=selected_config_id,
        selected_algorithm=selected_algorithm,
        selected_model_sha256=selected_sha256,
        is_model_registered_onchain=is_registered,
        nominal_coverage=float(trusted.get("nominal_coverage", 0.8)),
        selection_methodology=methodology,
        models=rows,
    )


def _forecast_row_to_response(row: dict[str, Any], *, forecaster: DemandForecaster | None) -> ForecastResponse:
    raw_pred = float(row["raw_prediction"])
    pred_count = float(row["predicted_count"])
    base_val = float(row["base_value"])
    raw_shap = list(row["shap_values_json"])
    shap_items = [
        ShapContributionResponse(
            feature=str(c["feature"]),  # type: ignore[arg-type]
            value=float(c.get("value", row["features_json"].get(c["feature"], 0.0))),
            shap_value=float(c["shap_value"]),
            abs_shap_value=float(c.get("abs_shap_value", abs(float(c["shap_value"])))),
        )
        for c in raw_shap
    ]
    add_err = abs((base_val + sum(c.shap_value for c in shap_items)) - raw_pred)
    stratum = str(assign_stratum_ids([pred_count])[0])

    model_sha256 = str(row["model_sha256"])
    model_version = (
        forecaster.config_id
        if isinstance(forecaster, DemandForecaster) and forecaster.model_sha256 == model_sha256
        else "0x" + model_sha256
    )
    return ForecastResponse(
        forecast_id=int(row["forecast_id"]),
        persisted=True,
        image_id=int(row["image_id"]),
        mode=row["mode"],
        feature_source=str(row["feature_source"]),
        dataset_image_id=int(row["dataset_image_id"]) if row.get("dataset_image_id") is not None else None,
        forecast_date=row["forecast_date"],
        period_start=row["period_start"],
        period_end=row["period_end"],
        features=dict(row["features_json"]),
        raw_prediction=raw_pred,
        predicted_count=pred_count,
        interval_low=float(row["interval_low"]),
        interval_high=float(row["interval_high"]),
        nominal_coverage=float(row["nominal_coverage"]),
        stratum=stratum,
        clipped_to_zero=bool(row["clipped_to_zero"]),
        model_version=model_version,
        model_sha256=model_sha256,
        base_value=base_val,
        shap_contributions=shap_items,
        shap_additivity_error=add_err,
        should_cache=row.get("should_cache"),
        created_at=row.get("created_at"),
    )


def _require_verified_forecaster(state: Any) -> DemandForecaster:
    forecaster: DemandForecaster | None = state.forecaster
    if forecaster is None or not isinstance(forecaster, DemandForecaster):
        raise ImageApiError(
            "Verified ML production model is unavailable (LRU fallback active)",
            code="model_unavailable",
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        )
    actual_sha = str(forecaster.model_sha256).strip().lower()
    if not hmac.compare_digest(actual_sha, EXPECTED_PRODUCTION_MODEL_SHA256):
        raise ImageApiError(
            "Loaded ML model SHA-256 does not match trusted production model digest",
            code="model_integrity_mismatch",
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        )
    return forecaster


def _features_equal(a: dict[str, Any], b: dict[str, Any]) -> bool:
    try:
        return (
            int(a["lag1"]) == int(b["lag1"])
            and int(a["lag2"]) == int(b["lag2"])
            and int(a["lag7"]) == int(b["lag7"])
            and int(a["weekday"]) == int(b["weekday"])
            and abs(float(a["mean7"]) - float(b["mean7"])) <= 1e-12
        )
    except (KeyError, TypeError, ValueError):
        return False


def build_ml_router(
    *,
    get_app_state_dep: Callable[..., Any],
    require_operator_dep: Callable[..., AuthenticatedPrincipal],
) -> APIRouter:
    """Create the LAB3-09C ML & SHAP (OPT-4) FastAPI router."""
    router = APIRouter(prefix="/api/ml", tags=["ML"])

    @router.get(
        "/models",
        summary="Compare evaluated ML models using real frozen scientific artifacts",
        response_model=MlModelsResponse,
        responses={
            503: {"model": ErrorResponse, "description": "Frozen ML evaluation artifacts unavailable."},
        },
    )
    def api_ml_models(state: Any = Depends(get_app_state_dep)) -> MlModelsResponse:
        return _load_models_comparison_from_artifacts(state)

    @router.get(
        "/predictions",
        summary="List persisted ML demand forecasts with 80% intervals and TreeSHAP (active scope)",
        response_model=ForecastListResponse,
        responses={
            422: VALIDATION_ERROR_DOC,
            400: {"model": ErrorResponse, "description": "Invalid query filter."},
            503: {"model": ErrorResponse, "description": "Database unavailable."},
        },
    )
    def api_ml_predictions(
        mode: Literal["live_runtime", "synthetic_demo"] | None = Query(default=None),
        image_id: int | None = Query(default=None, ge=1, le=UINT256_MAX),
        forecast_date: date | None = Query(default=None),
        limit: int = Query(default=50, ge=1, le=200),
        offset: int = Query(default=0, ge=0, le=JS_SAFE_INTEGER),
        state: Any = Depends(get_app_state_dep),
    ) -> ForecastListResponse:
        config: ApiConfig = state.config
        img_num = normalize_uint256(image_id, "image_id") if image_id is not None else None
        f_date = ensure_utc_date(forecast_date, "forecast_date") if forecast_date is not None else None

        try:
            with get_connection(config.database_url) as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        SELECT *
                        FROM ml_forecasts
                        WHERE chain_id = %s
                          AND deployment_id = %s
                          AND registry_address = %s
                          AND (%s::text IS NULL OR mode = %s)
                          AND (%s::numeric IS NULL OR image_id = %s)
                          AND (%s::date IS NULL OR forecast_date = %s)
                        ORDER BY forecast_date DESC, created_at DESC, forecast_id DESC
                        LIMIT %s OFFSET %s
                        """,
                        (
                            config.expected_chain_id,
                            config.deployment_id,
                            config.expected_image_registry,
                            mode,
                            mode,
                            img_num,
                            img_num,
                            f_date,
                            f_date,
                            limit,
                            offset,
                        ),
                    )
                    rows = _normalize_rows(cur.fetchall())
        except Exception as exc:
            LOGGER.warning("Database error listing ml_forecasts: %s", type(exc).__name__)
            raise ImageApiError(
                "Forecast storage temporarily unavailable",
                code="database_unavailable",
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            ) from exc

        items = [_forecast_row_to_response(r, forecaster=state.forecaster) for r in rows]
        return ForecastListResponse(
            items=items,
            total_returned=len(items),
            limit=limit,
            offset=offset,
            chain_id=config.expected_chain_id,
            deployment_id=config.deployment_id,
        )

    @router.get(
        "/predictions/{image_id}",
        summary="Get latest persisted ML forecast, 80% interval, and TreeSHAP explanation for an image",
        response_model=ForecastResponse,
        responses={
            422: VALIDATION_ERROR_DOC,
            400: {"model": ErrorResponse, "description": "Invalid image_id."},
            404: {"model": ErrorResponse, "description": "No persisted forecast found for image in active scope."},
            503: {"model": ErrorResponse, "description": "Database unavailable."},
        },
    )
    def api_ml_prediction_detail(
        image_id: int,
        mode: Literal["live_runtime", "synthetic_demo"] | None = Query(default=None),
        forecast_date: date | None = Query(default=None),
        state: Any = Depends(get_app_state_dep),
    ) -> ForecastResponse:
        if not 0 < image_id <= UINT256_MAX:
            raise ImageApiError("image_id must be a positive uint256", code="invalid_image_id", status_code=400)
        config: ApiConfig = state.config
        f_date = ensure_utc_date(forecast_date, "forecast_date") if forecast_date is not None else None

        try:
            with get_connection(config.database_url) as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        SELECT *
                        FROM ml_forecasts
                        WHERE chain_id = %s
                          AND deployment_id = %s
                          AND registry_address = %s
                          AND image_id = %s
                          AND (%s::text IS NULL OR mode = %s)
                          AND (%s::date IS NULL OR forecast_date = %s)
                        ORDER BY forecast_date DESC, created_at DESC, forecast_id DESC
                        LIMIT 1
                        """,
                        (
                            config.expected_chain_id,
                            config.deployment_id,
                            config.expected_image_registry,
                            image_id,
                            mode,
                            mode,
                            f_date,
                            f_date,
                        ),
                    )
                    rows = _normalize_rows(cur.fetchall())
        except Exception as exc:
            LOGGER.warning("Database error reading forecast for image_id=%s: %s", image_id, type(exc).__name__)
            raise ImageApiError(
                "Forecast storage temporarily unavailable",
                code="database_unavailable",
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            ) from exc

        if not rows:
            raise ImageApiError(
                "No persisted ML forecast found for this image in the active deployment scope",
                code="forecast_not_found",
                status_code=404,
            )
        return _forecast_row_to_response(rows[0], forecaster=state.forecaster)

    @router.post(
        "/predict",
        summary="Run verified LightGBM demand forecast + 80% interval + TreeSHAP (Operator only)",
        response_model=ForecastResponse,
        responses={
            400: {"model": ErrorResponse, "description": "Invalid mode, date, or feature parameters."},
            401: {"model": ErrorResponse, "description": "Valid Bearer token required."},
            403: {"model": ErrorResponse, "description": "Operator privileges required."},
            404: {"model": ErrorResponse, "description": "Image not found in active deployment scope."},
            422: {"model": ErrorResponse, "description": "Anomalous or invalid ML feature vector."},
            503: {"model": ErrorResponse, "description": "Verified ML model or database unavailable."},
        },
    )
    def api_ml_predict(
        payload: PredictRequest,
        _operator: AuthenticatedPrincipal = Depends(require_operator_dep),
        state: Any = Depends(get_app_state_dep),
    ) -> ForecastResponse:
        forecaster = _require_verified_forecaster(state)
        config: ApiConfig = state.config

        if payload.image_id is None and payload.features is None:
            raise ImageApiError(
                "Provide either image_id (for persisted forecast) or features (for ad-hoc validation/SHAP)",
                code="invalid_predict_request",
                status_code=400,
            )
        if payload.image_id is not None and payload.features is not None:
            raise ImageApiError(
                "Specify either image_id or explicit features, not both simultaneously",
                code="invalid_predict_request",
                status_code=400,
            )

        # Path A: Ad-hoc 5-feature validation & TreeSHAP explanation (strictly validates anomalies, no fake DB row!)
        if payload.features is not None:
            try:
                validated_features = validate_feature_record(payload.features)
                pred = forecaster.predict_one(validated_features, include_interval=True, include_shap=True)
            except FeatureValidationError as exc:
                raise ImageApiError(str(exc), code="invalid_features", status_code=status.HTTP_422_UNPROCESSABLE_CONTENT) from exc
            except Exception as exc:
                LOGGER.warning("ML ad-hoc inference failed: %s", type(exc).__name__)
                raise ImageApiError("ML inference failed", code="inference_error", status_code=500) from exc

            add_err = float(pred["shap_additivity_error"])
            if add_err >= SHAP_ADDITIVITY_TOL:
                raise ImageApiError("SHAP additivity verification failed", code="shap_additivity_error", status_code=500)

            return ForecastResponse(
                forecast_id=None,
                persisted=False,
                image_id=None,
                mode="adhoc_validation",
                feature_source="adhoc_request",
                dataset_image_id=None,
                forecast_date=None,
                period_start=None,
                period_end=None,
                features=dict(validated_features),
                raw_prediction=float(pred["raw_prediction"]),
                predicted_count=float(pred["prediction"]),
                interval_low=float(pred["lower"]),
                interval_high=float(pred["upper"]),
                nominal_coverage=float(pred["nominal_coverage"]),
                stratum=str(pred["stratum"]),
                clipped_to_zero=bool(pred["clipped_to_zero"]),
                model_version=forecaster.config_id,
                model_sha256=forecaster.model_sha256,
                base_value=float(pred["shap_base_value"]),
                shap_contributions=[
                    ShapContributionResponse(
                        feature=str(c["feature"]),  # type: ignore[arg-type]
                        value=float(c["value"]),
                        shap_value=float(c["shap_value"]),
                        abs_shap_value=float(c["abs_shap_value"]),
                    )
                    for c in pred["shap_contributions"]
                ],
                shap_additivity_error=add_err,
                should_cache=None,
                created_at=datetime.now(timezone.utc),
            )

        # Path B: Persisted image forecast in active deployment scope (strict live_runtime / synthetic_demo isolation)
        assert payload.image_id is not None
        now_utc = datetime.now(timezone.utc)
        target_date = payload.forecast_date or now_utc.date()

        if payload.mode == "live_runtime" and target_date > now_utc.date():
            raise ImageApiError(
                "live_runtime forecast_date cannot be in the future (prevents incomplete-day data leakage)",
                code="future_forecast_date",
                status_code=400,
            )
        if payload.mode == "synthetic_demo" and payload.forecast_date is None:
            raise ImageApiError(
                "synthetic_demo requires an explicit forecast_date within VAL_SELECT (2026-10-05..2026-10-11)",
                code="missing_forecast_date",
                status_code=400,
            )

        with get_connection(config.database_url) as conn:
            image_row = get_image(
                conn,
                chain_id=config.expected_chain_id,
                deployment_id=config.deployment_id,
                registry_address=config.expected_image_registry,
                image_id=payload.image_id,
            )
            if image_row is None:
                raise ImageApiError(
                    "Image not found in active deployment scope",
                    code="image_not_found",
                    status_code=404,
                )

            if payload.mode == "live_runtime":
                if payload.dataset_image_id is not None:
                    raise ImageApiError(
                        "dataset_image_id is forbidden in live_runtime mode",
                        code="mode_isolation_violation",
                        status_code=400,
                    )
                try:
                    extracted = build_live_ml_features(
                        conn,
                        chain_id=config.expected_chain_id,
                        deployment_id=config.deployment_id,
                        registry_address=config.expected_image_registry,
                        image_id=payload.image_id,
                        forecast_date=target_date,
                        now=now_utc,
                    )
                except (QueryValidationError, ValueError) as exc:
                    raise ImageApiError(str(exc), code="feature_extraction_error", status_code=400) from exc
                features = dict(extracted["features"])
                feature_source = str(extracted["feature_source"])
                effective_dataset_id: int | None = None
            else:
                img_ds_id = image_row.get("dataset_image_id")
                effective_dataset_id = payload.dataset_image_id if payload.dataset_image_id is not None else img_ds_id
                if effective_dataset_id is None:
                    raise ImageApiError(
                        "synthetic_demo requires dataset_image_id mapped on the image",
                        code="missing_dataset_image_id",
                        status_code=400,
                    )
                if img_ds_id is not None and int(effective_dataset_id) != int(img_ds_id):
                    raise ImageApiError(
                        "Requested dataset_image_id does not match the image's mapped dataset_image_id",
                        code="dataset_image_id_mismatch",
                        status_code=400,
                    )
                try:
                    extracted = extract_synthetic_demo_features(
                        dataset_image_id=int(effective_dataset_id),
                        forecast_date=target_date,
                        require_val_select=True,
                    )
                except OraclePreparationError as exc:
                    raise ImageApiError(str(exc), code="invalid_demo_features", status_code=400) from exc
                features = dict(extracted["features"])
                feature_source = str(extracted["feature_source"])

            try:
                pred = forecaster.predict_one(features, include_interval=True, include_shap=True)
            except FeatureValidationError as exc:
                raise ImageApiError(str(exc), code="invalid_features", status_code=status.HTTP_422_UNPROCESSABLE_CONTENT) from exc

            if float(pred["shap_additivity_error"]) >= SHAP_ADDITIVITY_TOL:
                raise ImageApiError("SHAP additivity check failed", code="shap_additivity_error", status_code=500)

            # Reuse exact matching persisted forecast if already saved for (scope, image, mode, date, model, features)
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT *
                    FROM ml_forecasts
                    WHERE chain_id = %s
                      AND deployment_id = %s
                      AND registry_address = %s
                      AND image_id = %s
                      AND mode = %s
                      AND forecast_date = %s
                      AND model_sha256 = %s
                    ORDER BY created_at DESC, forecast_id DESC
                    LIMIT 10
                    """,
                    (
                        config.expected_chain_id,
                        config.deployment_id,
                        config.expected_image_registry,
                        payload.image_id,
                        payload.mode,
                        target_date,
                        forecaster.model_sha256,
                    ),
                )
                existing_rows = _normalize_rows(cur.fetchall())

            for existing in existing_rows:
                if _features_equal(existing["features_json"], features):
                    return _forecast_row_to_response(existing, forecaster=forecaster)

            period_start, period_end, _start_ts, _end_ts = date_to_utc_period_bounds(target_date)
            saved = save_ml_forecast(
                conn,
                chain_id=config.expected_chain_id,
                deployment_id=config.deployment_id,
                registry_address=config.expected_image_registry,
                image_id=payload.image_id,
                model_sha256=forecaster.model_sha256,
                forecast_date=target_date,
                period_start=period_start,
                period_end=period_end,
                mode=payload.mode,
                feature_source=feature_source,
                dataset_image_id=effective_dataset_id,
                features=features,
                raw_prediction=float(pred["raw_prediction"]),
                predicted_count=float(pred["prediction"]),
                interval_low=float(pred["lower"]),
                interval_high=float(pred["upper"]),
                nominal_coverage=float(pred["nominal_coverage"]),
                clipped_to_zero=bool(pred["clipped_to_zero"]),
                shap_values=pred["shap_contributions"],
                base_value=float(pred["shap_base_value"]),
                should_cache=None,
            )

        return _forecast_row_to_response(saved, forecaster=forecaster)

    return router
