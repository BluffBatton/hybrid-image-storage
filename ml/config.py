"""Single source of truth for ML data-pipeline paths, schema, and split rules."""

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DATA_DIR = REPO_ROOT / "data"
DEFAULT_ARTIFACTS_DIR = REPO_ROOT / "ml" / "artifacts"
DEFAULT_PREPARED_DIR = DEFAULT_ARTIFACTS_DIR / "prepared"
DEFAULT_MODELS_DIR = DEFAULT_ARTIFACTS_DIR / "models"
DEFAULT_FIGURES_DIR = DEFAULT_ARTIFACTS_DIR / "figures"
DEFAULT_TRUSTED_MANIFEST_PATH = REPO_ROOT / "ml" / "trusted_artifacts.json"

SEED = 42
MANIFEST_SCHEMA_VERSION = "1.0"
MANIFEST_FILENAME = "data_manifest.json"
TUNING_RESULTS_FILENAME = "tuning_results.csv"
MODEL_SELECTION_FILENAME = "model_selection.json"
MODEL_MANIFEST_FILENAME = "model_manifest.json"
MODEL_MANIFEST_SCHEMA_VERSION = "1.0"
CALIBRATION_FILENAME = "calibration.json"
EVALUATION_SUMMARY_FILENAME = "evaluation_summary.json"
MODEL_COMPARISON_FILENAME = "model_comparison.csv"
TEST_PREDICTIONS_FILENAME = "test_predictions.csv"

NOMINAL_COVERAGE = 0.80
MIN_STRATUM_SIZE = 30
BOOTSTRAP_RESAMPLES = 1000
BOOTSTRAP_CI_LEVEL = 0.95
NFR02_MIN_IMPROVEMENT_PCT = 10.0
NFR07_MAX_TRAIN_TIME_SEC = 600.0
NFR07_MAX_BATCH_1000_SEC = 5.0

ID_COLUMNS: tuple[str, ...] = ("image_id", "date")
NUMERIC_FEATURE_COLUMNS: tuple[str, ...] = ("lag1", "lag2", "lag7", "mean7")
CATEGORICAL_FEATURE_COLUMNS: tuple[str, ...] = ("weekday",)
FEATURE_COLUMNS: tuple[str, ...] = NUMERIC_FEATURE_COLUMNS + CATEGORICAL_FEATURE_COLUMNS
TARGET_COLUMN = "target_count"
OUTPUT_COLUMNS: tuple[str, ...] = ID_COLUMNS + FEATURE_COLUMNS + (TARGET_COLUMN,)

SOURCE_REQUIRED_COLUMNS: dict[str, tuple[str, ...]] = {
    "raw/images.csv": ("image_id",),
    "raw/access_log.csv": (
        "request_id",
        "timestamp",
        "image_id",
        "request_type",
        "status",
    ),
    "processed/daily_features.csv": (
        "image_id",
        "date",
        "target_count",
        "lag1",
        "lag2",
        "lag7",
        "mean7",
        "weekday",
        "split",
    ),
}

SPLIT_ORDER: tuple[str, ...] = ("train", "val_select", "val_cal", "test")
SPLIT_FILENAMES: dict[str, str] = {
    "train": "train.csv",
    "val_select": "val_select.csv",
    "val_cal": "val_cal.csv",
    "test": "test.csv",
}

VAL_SELECT_DAYS = 7
VAL_CAL_DAYS = 7
WEEKDAY_MIN = 0
WEEKDAY_MAX = 6
MEAN7_TOLERANCE = 1e-8
