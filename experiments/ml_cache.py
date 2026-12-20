"""Frozen-model comparisons, chronological perturbations and cache replay."""
from collections import Counter
import csv
from datetime import date, timedelta
import hashlib
import json
from time import perf_counter_ns

import joblib
import numpy as np
import pandas as pd

from backend.cache.simulator import (generate_synthetic_encrypted_sizes, run_strategy_simulation,
                                     simulate_single_strategy)
from backend.crypto_storage import MIN_ENCRYPTED_SIZE
from ml.evaluate import predict_raw_and_postprocessed
from ml.metrics import evaluate_predictions
from ml.train import (build_lightgbm, build_poisson_pipeline, build_random_forest,
                      extract_features_and_target, predict_baseline)

from .common import FROZEN, ROOT

BASELINE = "baseline_persistence"
METHODS = (BASELINE, "poisson", "random_forest", "lightgbm")
FEATURES = ["lag1", "lag2", "lag7", "mean7", "weekday"]
ARCHIVE = json.loads((ROOT / "ml/frozen_package.json").read_text(encoding="utf-8"))["files"]


def verified_file(name):
    path = FROZEN / name
    entry = ARCHIVE[name]
    if path.stat().st_size != entry["bytes"] or hashlib.file_digest(path.open("rb"), "sha256").hexdigest() != entry["sha256"]:
        raise RuntimeError(f"Frozen file failed verification: {name}")
    return path


def estimators():
    manifest = json.loads(verified_file("model_manifest.json").read_text(encoding="utf-8"))
    return {key: joblib.load(verified_file(entry["artifact_path"])) for key, entry in manifest["models"].items()}


def predict(method, models, frame):
    model = models.get(method)
    if method == BASELINE:
        return predict_baseline(frame)
    return predict_raw_and_postprocessed(method, model, frame)[1]


def paired(log, args):
    data = pd.read_csv(verified_file("test_predictions.csv"), dtype={"date": str})
    keys = ["image_id", "date"]
    matrix = data.pivot(index=keys, columns="model_id", values="prediction").loc[:, list(METHODS)]
    target = data.pivot(index=keys, columns="model_id", values="target_count").loc[:, list(METHODS)]
    if not target.eq(target[BASELINE], axis=0).all().all() or matrix.isna().any().any():
        raise RuntimeError("The four frozen methods disagree on TEST keys or labels")
    days = sorted(matrix.index.get_level_values("date").unique())
    rng = np.random.default_rng(args.seed)
    resamples = 200 if args.series == "pilot" else 10_000
    blocks = {}
    for length in (1, 2, 3):
        starts = rng.integers(0, len(days) - length + 1, (resamples, int(np.ceil(len(days)/length))))
        blocks[length] = (starts[..., None] + np.arange(length)).reshape(resamples, -1)[:, :len(days)]
    baseline = matrix[BASELINE].to_numpy()
    truth = target[BASELINE].to_numpy()
    for method in METHODS:
        error = np.abs(matrix[method].to_numpy() - truth)
        reference = np.abs(baseline - truth)
        per_day = pd.DataFrame({"date": matrix.index.get_level_values("date"), "abs_error": error,
                                "abs_baseline": reference, "sq_error": error**2,
                                "sq_baseline": reference**2, "target": truth}).groupby("date")
        for day, values in per_day:
            log.add("E06", phase="day", model=method, date=day, rows=len(values),
                    sum_absolute_error=float(values["abs_error"].sum()),
                    sum_squared_error=float(values["sq_error"].sum()), target_sum=int(values["target"].sum()))
        daily = per_day[["abs_error", "abs_baseline", "sq_error", "sq_baseline", "target"]].sum()
        daily_counts = per_day.size().to_numpy()
        point = evaluate_predictions(truth, matrix[method].to_numpy(), apply_postprocess=False)
        for block_length, indices in blocks.items():
            ash, absref, sq, sqref, target_sum = daily.to_numpy()[indices].sum(axis=1).T
            n = daily_counts[indices].sum(axis=1)
            differences = {"mae": (ash-absref)/n,
                           "rmse": np.sqrt(sq/n)-np.sqrt(sqref/n),
                           "wape": 100*(ash-absref)/target_sum,
                           "improvement_pct": 100*(absref-ash)/absref}
            for metric, samples in differences.items():
                low, high = np.quantile(samples, (0.025, 0.975))
                log.add("E06", phase="paired_ci", model=method, metric=metric, ci_low=float(low), ci_high=float(high),
                        block_days=block_length, resamples=resamples, n_days=len(days),
                        point_mae=float(point["mae"]), point_rmse=float(point["rmse"]), point_wape=float(point["wape"]),
                        improvement_pct=float(100*(reference.mean()-error.mean())/reference.mean()))


def _lag_panel(panel, counts):
    group = counts.groupby(panel["image_id"], sort=False)
    result = pd.DataFrame({"lag1": group.shift(1), "lag2": group.shift(2), "lag7": group.shift(7)})
    result["mean7"] = sum(group.shift(i) for i in range(1, 8)) / 7
    result["weekday"] = pd.to_datetime(panel["date"]).dt.dayofweek
    return result


def robustness(log, args):
    panel = pd.read_csv(ROOT / "data/processed/daily_features.csv").sort_values(
        ["image_id", "date"], ignore_index=True)
    truth = panel["target_count"]
    selected = panel["split"].eq("test")
    if args.series == "pilot":
        selected &= panel["image_id"].le(40)
    rng = np.random.default_rng(args.seed)
    mask = rng.random(len(panel))
    signs = rng.choice([-1, 1], size=len(panel))
    models = estimators()
    for level in (0.0, 0.05, 0.10, 0.20):
        counts = truth.copy()
        changed = mask < level
        delta = np.maximum(1, np.rint(0.2 * truth).astype(int))
        counts.loc[changed] = (counts + delta*signs).clip(lower=0).loc[changed]
        features = _lag_panel(panel, counts).loc[selected].copy()
        features[["lag1", "lag2", "lag7"]] = features[["lag1", "lag2", "lag7"]].astype(int)
        target = truth.loc[selected].to_numpy()
        for method in METHODS:
            forecast = predict(method, models, features)
            for day, positions in panel.loc[selected].groupby("date").indices.items():
                measures = evaluate_predictions(target[positions], forecast[positions], apply_postprocess=False)
                log.add("E07", phase="noise", model=method, date=day, level=level,
                        rows=len(positions), perturbed_history_rows=int((counts != truth).sum()), **measures)


def learning(log, args):
    train = pd.read_csv(verified_file("prepared/train.csv"))
    validation = pd.read_csv(verified_file("prepared/val_select.csv"))
    dates = sorted(train["date"].unique())
    x_val, y_val = extract_features_and_target(validation)
    day_mask = validation["date"].eq(validation["date"].min()).to_numpy()
    x_batch = x_val.loc[day_mask]
    if len(x_batch) != 1000:
        raise RuntimeError("Expected 1,000 images for the inference batch")
    config = json.loads(verified_file("model_manifest.json").read_text(encoding="utf-8"))["models"]
    lgb = dict(config["lightgbm"]["hyperparameters"])
    lgb.pop("early_stopping_rounds")
    lgb["n_estimators"] = config["lightgbm"]["actual_iterations"]
    builders = {"poisson": lambda: build_poisson_pipeline(**config["poisson"]["hyperparameters"]),
                "random_forest": lambda: build_random_forest(**config["random_forest"]["hyperparameters"], seed=args.seed),
                "lightgbm": lambda: build_lightgbm(**lgb, seed=args.seed)}
    for days in ([7] if args.series == "pilot" else [7, 14, 28, 42, 49]):
        window = train.loc[train["date"].isin(dates[:days])]
        x_train, y_train = extract_features_and_target(window)
        for method in METHODS:
            model = builders[method]() if method in builders else None
            start = perf_counter_ns()
            if method == "lightgbm":
                model.fit(x_train, y_train, categorical_feature=["weekday"])
            elif model is not None:
                model.fit(x_train, y_train)
            fit_ms = (perf_counter_ns()-start)/1e6 if model is not None else 0
            start = perf_counter_ns()
            batch = predict(method, {method: model}, x_batch)
            duration = (perf_counter_ns()-start)/1e6
            if len(batch) != 1000:
                raise RuntimeError("Unexpected batch length")
            definition = evaluate_predictions(y_val, predict(method, {method: model}, x_val), apply_postprocess=False)
            log.add("E08", phase="learning", model=method, train_days=days, train_daily_rows=len(window),
                    raw_training_requests=int(window["target_count"].sum()), batch_rows=len(batch),
                    fit_ms=fit_ms, predict_ms=duration, split="VAL_SELECT", **definition)


def replay(log, args):
    result = run_strategy_simulation(output_dir=log.directory)
    log.save("historical-replay.json", result)
    log.add("E09", phase="historical_replay", source="frozen_TEST", latency_kind="simulation")


def seasonal(log, args):
    rng = np.random.default_rng(args.seed)
    panel = pd.read_csv(verified_file("prepared/train.csv"))
    ranked = panel.groupby("image_id")["target_count"].sum().sort_values(
        ascending=False, kind="stable").index.to_numpy()
    pilot = args.series == "pilot"
    if pilot:
        ranked = ranked[:50]
    days = [date(2026, 10, 12) + timedelta(days=i) for i in range(21)]
    eval_requests = 500 if pilot else 15_779
    base_weights = (1 + np.arange(len(ranked))) ** -1.1
    group = np.arange(len(ranked)) * 7 // len(ranked)
    day_weights = np.array([1.25 if day.weekday() >= 5 else 1.0 for day in days])
    day_counts = np.concatenate(tuple(rng.multinomial(total, p/p.sum()) for total, p in
                                     ((eval_requests//2, day_weights[:7]), (eval_requests, day_weights[7:]))))
    traces, records = {}, []
    sizes = generate_synthetic_encrypted_sizes([int(image) for image in ranked], seed=42)
    prior = []
    evaluation = [day.isoformat() for day in days[7:]]
    for day, n in zip(days, day_counts, strict=True):
        iso = day.isoformat()
        weights = base_weights * np.where(group == day.weekday(), 2.0, 1.0)
        images = rng.choice(ranked, size=n, p=weights/weights.sum())
        offsets = np.sort(rng.integers(0, 86400, size=n))
        events = [(i, f"{iso}T{offset//3600:02d}:{offset%3600//60:02d}:{offset%60:02d}Z", int(image))
                  for i, (offset, image) in enumerate(zip(offsets, images, strict=True))]
        traces[iso] = events
        counter = Counter(int(x) for x in images)
        records.extend((int(image), iso, counter[int(image)]) for image in ranked)
        if iso not in evaluation:
            prior.append(sum(sizes[int(image)] for image in images))
    raw = pd.DataFrame(records, columns=["image_id", "date", "target_count"])
    features = _lag_panel(raw, raw["target_count"]).loc[raw["date"].isin(evaluation)].copy()
    features[["lag1", "lag2", "lag7"]] = features[["lag1", "lag2", "lag7"]].astype(int)
    models = estimators()
    size = int(0.10*sum(sizes.values()))
    log.save("seasonal_predictions_source.json", {"trace": traces, "encrypted_sizes": sizes, "capacity_bytes": size,
                                                    "rank_source": "TRAIN target totals", "zipf": 1.1,
                                                    "group_multiplier": 2, "weekend_multiplier": 1.25})
    plain_served = sum(sizes[image]-MIN_ENCRYPTED_SIZE for day in evaluation for _, _, image in traces[day])
    for method in ("lru", *METHODS):
        predictions = None
        if method != "lru":
            predicted = raw.loc[features.index, ["date", "image_id"]].copy()
            predicted["value"] = predict(method, models, features)
            predictions = {day: rows.set_index("image_id")["value"].to_dict() for day, rows in predicted.groupby("date")}
        result = simulate_single_strategy(strategy_id=method, display_name=method, model_id=None if predictions is None else method,
                                          test_dates=evaluation, requests_by_test_date=traces, prior_daily_user_bytes=prior,
                                          predictions_by_date=predictions, encrypted_sizes=sizes, capacity_bytes=size)
        log.add("E09", phase="seasonal", latency_kind="simulation", capacity_bytes=size,
                catalog_encrypted_bytes=sum(sizes.values()), served_plain_bytes=plain_served,
                prefetch_cipher_to_plain_ratio=result.prefetch_bytes/plain_served, **result.to_dict())
