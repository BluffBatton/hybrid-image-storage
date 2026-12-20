"""Scientific Matplotlib visualization for LAB3-04 (8 mandatory 300-DPI PNG plots).

All plots use Ukrainian titles/axis labels with English technical identifiers,
clean typography, and exclusively factual experiment outputs.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import matplotlib

matplotlib.use("Agg")

import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

from ml.config import FEATURE_COLUMNS

MODEL_ORDER: tuple[str, ...] = (
    "baseline_persistence",
    "poisson",
    "random_forest",
    "lightgbm",
)
MODEL_LABELS: dict[str, str] = {
    "baseline_persistence": "Baseline (lag1)",
    "poisson": "PoissonRegressor",
    "random_forest": "RandomForest",
    "lightgbm": "LGBMRegressor",
}
MODEL_COLORS: dict[str, str] = {
    "baseline_persistence": "#64748B",
    "poisson": "#0EA5E9",
    "random_forest": "#F59E0B",
    "lightgbm": "#6366F1",
}
WEEKDAY_LABELS_UK: tuple[str, ...] = ("Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Нд")
SEGMENT_ORDER: tuple[str, ...] = (
    "very_low_tail",
    "low",
    "medium_high",
    "top_10_hot",
)
SEGMENT_LABELS_UK: dict[str, str] = {
    "very_low_tail": "Хвіст (<10 / TRAIN)",
    "low": "Низький (10–48)",
    "medium_high": "Середній/вис. (≥49)",
    "top_10_hot": "Топ-10 (за TRAIN)",
}


def _apply_style() -> None:
    plt.rcParams.update(
        {
            "figure.dpi": 150,
            "savefig.dpi": 300,
            "font.family": "DejaVu Sans",
            "font.size": 10,
            "axes.titlesize": 11.5,
            "axes.titleweight": "bold",
            "axes.labelsize": 10,
            "axes.grid": True,
            "grid.alpha": 0.25,
            "grid.linestyle": "--",
            "axes.spines.top": False,
            "axes.spines.right": False,
            "legend.frameon": True,
            "legend.facecolor": "white",
            "legend.framealpha": 0.9,
        }
    )


def _save_fig(fig: plt.Figure, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(path, dpi=300, bbox_inches="tight", facecolor="white")
    plt.close(fig)


def plot_01_learning_curves(
    learning_curves: dict[str, Any],
    output_path: Path,
) -> None:
    """Plot 1: Prefix learning curves on TRAIN -> VAL_SELECT and LightGBM iteration curve."""
    _apply_style()
    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(13, 5))

    prefixes = learning_curves["prefix_days"]
    baseline_val_mae = learning_curves["baseline_val_select_mae"]
    ax1.axhline(
        baseline_val_mae,
        color=MODEL_COLORS["baseline_persistence"],
        linestyle="--",
        linewidth=1.5,
        label=f"Baseline (lag1): {baseline_val_mae:.4f}",
    )

    for model_id in ("poisson", "random_forest", "lightgbm"):
        vals = learning_curves["prefix_val_select_mae"][model_id]
        ax1.plot(
            prefixes,
            vals,
            marker="o",
            linewidth=2.0,
            color=MODEL_COLORS[model_id],
            label=MODEL_LABELS[model_id],
        )

    ax1.set_title("Криві навчання за хронологічними префіксами TRAIN")
    ax1.set_xlabel("Розмір префікса TRAIN (діб; 1 000 зображень/добу)")
    ax1.set_ylabel("MAE на VAL_SELECT (звернень/добу)")
    ax1.set_xticks(prefixes)
    ax1.legend(loc="upper right", fontsize=8.5)

    iter_curve = learning_curves["lgbm_iteration_curve"]
    iters = iter_curve["iterations"]
    ax2.plot(
        iters,
        iter_curve["train_l1"],
        color="#0EA5E9",
        linewidth=2.0,
        label="TRAIN MAE (L1)",
    )
    ax2.plot(
        iters,
        iter_curve["val_select_l1"],
        color="#6366F1",
        linewidth=2.0,
        label="VAL_SELECT MAE (L1)",
    )
    best_it = int(iter_curve["best_iteration"])
    ax2.axvline(
        best_it,
        color="#EF4444",
        linestyle=":",
        linewidth=1.6,
        label=f"best_iteration = {best_it}",
    )
    ax2.set_title("Динаміка бустингу LGBMRegressor (lgbm_11)")
    ax2.set_xlabel("Кількість ітерацій (дерев)")
    ax2.set_ylabel("MAE / L1 (звернень/добу)")
    ax2.legend(loc="upper right", fontsize=8.5)

    fig.suptitle(
        "Графік 1. Криві навчання (допоміжні прогони TRAIN → VAL_SELECT без TEST)",
        fontsize=12.5,
        fontweight="bold",
        y=1.02,
    )
    fig.tight_layout()
    _save_fig(fig, output_path)


def plot_02_predicted_vs_actual(
    y_true: np.ndarray,
    y_pred: np.ndarray,
    selected_label: str,
    mae: float,
    rmse: float,
    output_path: Path,
) -> None:
    """Plot 2: Predicted vs Actual on TEST with symlog scale and ideal y=y_hat diagonal."""
    _apply_style()
    fig, ax = plt.subplots(figsize=(7.5, 6.2))

    max_val = float(max(np.max(y_true), np.max(y_pred), 1.0))
    ax.scatter(
        y_true,
        y_pred,
        s=12,
        alpha=0.25,
        color=MODEL_COLORS["lightgbm"],
        edgecolors="none",
        rasterized=True,
        label=f"Спостереження TEST (n = {len(y_true):,})",
    )
    grid = np.concatenate(([0.0], np.geomspace(0.1, max_val * 1.1, 200)))
    ax.plot(grid, grid, color="#EF4444", linestyle="--", linewidth=1.8, label="Ідеальний прогноз (y = ŷ)")

    ax.set_xscale("symlog", linthresh=1.0)
    ax.set_yscale("symlog", linthresh=1.0)
    ax.set_xlim(-0.08, max_val * 1.15)
    ax.set_ylim(-0.08, max_val * 1.15)
    ax.set_title(
        f"Графік 2. Прогноз проти факту на TEST: {selected_label}\n"
        f"(MAE = {mae:.4f}, RMSE = {rmse:.4f}, шкала symlog, linthresh = 1)"
    )
    ax.set_xlabel("Фактичний попит target_count (звернень/добу)")
    ax.set_ylabel("Прогнозований попит ŷ (звернень/добу)")
    ax.legend(loc="upper left", fontsize=9)
    fig.tight_layout()
    _save_fig(fig, output_path)


def plot_03_residuals_distribution(
    y_true: np.ndarray,
    y_pred: np.ndarray,
    selected_label: str,
    output_path: Path,
) -> None:
    """Plot 3: Residuals histogram (zoomed central range + tail stats) and residuals vs predicted."""
    _apply_style()
    residuals = y_true - y_pred
    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(13, 5))

    clip_lo, clip_hi = -10.0, 10.0
    in_range = residuals[(residuals >= clip_lo) & (residuals <= clip_hi)]
    n_outside = int(len(residuals) - len(in_range))
    pct_outside = 100.0 * n_outside / len(residuals)

    ax1.hist(in_range, bins=50, color="#6366F1", alpha=0.82, edgecolor="white", linewidth=0.4)
    ax1.axvline(0.0, color="#111827", linestyle="--", linewidth=1.4, label="Нульовий залишок (0)")
    mean_res = float(np.mean(residuals))
    ax1.axvline(
        mean_res,
        color="#EF4444",
        linestyle="-",
        linewidth=1.5,
        label=f"Середній залишок (y − ŷ) = {mean_res:+.3f}",
    )
    ax1.set_yscale("log")
    ax1.set_title(
        f"Розподіл залишків e = y − ŷ у межах [{clip_lo:.0f}, {clip_hi:.0f}]\n"
        f"(поза вікном: {n_outside} рядків / {pct_outside:.2f}%, діапазон [{residuals.min():.1f}, {residuals.max():.1f}])"
    )
    ax1.set_xlabel("Залишок y − ŷ (звернень/добу)")
    ax1.set_ylabel("Кількість спостережень (лог. шкала)")
    ax1.legend(loc="upper right", fontsize=8.5)

    ax2.scatter(
        y_pred,
        residuals,
        s=11,
        alpha=0.25,
        color="#0EA5E9",
        edgecolors="none",
        rasterized=True,
    )
    ax2.axhline(0.0, color="#EF4444", linestyle="--", linewidth=1.5)
    ax2.set_xscale("symlog", linthresh=1.0)
    ax2.set_yscale("symlog", linthresh=1.0)
    ax2.set_xlim(-0.08, float(max(np.max(y_pred), 1.0)) * 1.15)
    ax2.set_title("Залишки e = y − ŷ проти прогнозу ŷ (гетероскедастичність)")
    ax2.set_xlabel("Прогнозований попит ŷ (звернень/добу, symlog)")
    ax2.set_ylabel("Залишок y − ŷ (звернень/добу, symlog)")

    fig.suptitle(
        f"Графік 3. Аналіз залишків на TEST: {selected_label}",
        fontsize=12.5,
        fontweight="bold",
        y=1.02,
    )
    fig.tight_layout()
    _save_fig(fig, output_path)


def plot_04_feature_importance_shap(
    shap_matrix: np.ndarray,
    X_test: pd.DataFrame,
    shap_summary: dict[str, Any],
    selected_label: str,
    output_path: Path,
) -> None:
    """Plot 4: Global mean(|SHAP|) bar chart and per-observation SHAP impact plot."""
    _apply_style()
    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(13, 5))

    mean_abs = np.array(
        [shap_summary["global_mean_abs_shap"][col] for col in FEATURE_COLUMNS], dtype=np.float64
    )
    order = np.argsort(mean_abs)
    ordered_cols = [FEATURE_COLUMNS[i] for i in order]
    ordered_vals = mean_abs[order]

    bars = ax1.barh(ordered_cols, ordered_vals, color="#6366F1", alpha=0.9)
    for bar, val in zip(bars, ordered_vals):
        ax1.text(
            val + max(ordered_vals) * 0.015,
            bar.get_y() + bar.get_height() / 2,
            f"{val:.4f}",
            va="center",
            fontsize=9,
            fontweight="bold",
        )
    ax1.set_xlim(0.0, max(ordered_vals) * 1.22)
    ax1.set_title(f"Глобальна важливість: mean(|SHAP|)\n(усі {len(X_test):,} спостережень TEST)")
    ax1.set_xlabel("Середній абсолютний внесок SHAP (звернень/добу)")
    ax1.set_ylabel("Ознака моделі")

    # Subsample deterministically for readable scatter overlay while keeping all 5 features exact.
    rng = np.random.default_rng(42)
    n_sub = min(2500, len(X_test))
    sample_idx = rng.choice(len(X_test), size=n_sub, replace=False)
    cmap = plt.get_cmap("coolwarm")
    for y_pos, feat_idx in enumerate(order):
        col = FEATURE_COLUMNS[feat_idx]
        sv = shap_matrix[sample_idx, feat_idx]
        fv = X_test[col].to_numpy(dtype=np.float64)[sample_idx]
        fv_scaled = np.log1p(np.maximum(0.0, fv))
        denom = float(np.max(fv_scaled) - np.min(fv_scaled))
        norm_fv = (fv_scaled - np.min(fv_scaled)) / denom if denom > 0 else np.zeros_like(fv_scaled)
        jitter = rng.uniform(-0.22, 0.22, size=len(sv))
        sc = ax2.scatter(
            sv,
            y_pos + jitter,
            c=norm_fv,
            cmap=cmap,
            s=9,
            alpha=0.5,
            edgecolors="none",
            rasterized=True,
        )
    ax2.axvline(0.0, color="#111827", linestyle="--", linewidth=1.2)
    ax2.set_yticks(range(len(ordered_cols)))
    ax2.set_yticklabels(ordered_cols)
    ax2.set_xscale("symlog", linthresh=1.0)
    ax2.set_title(
        f"Напрям і розкид внесків SHAP (до clipping)\n"
        f"(детермінована підвибірка {n_sub:,} із {len(X_test):,} рядків)"
    )
    ax2.set_xlabel("Внесок SHAP у прогноз (звернень/добу, symlog)")
    cbar = fig.colorbar(sc, ax=ax2, pad=0.02)
    cbar.set_label("Значення ознаки (log1p, норм. окремо для кожної ознаки)", fontsize=8.0)

    fig.suptitle(
        f"Графік 4. Важливість 5 ознак SHAP (TreeSHAP, TEST n = {len(X_test):,}, {selected_label})",
        fontsize=12,
        fontweight="bold",
        y=1.02,
    )
    fig.tight_layout()
    _save_fig(fig, output_path)


def plot_05_model_comparison_ci(
    evaluation_models: dict[str, Any],
    output_path: Path,
) -> None:
    """Plot 5: Bar comparison of MAE, RMSE, and WAPE on TEST with 95% day-block bootstrap CI."""
    _apply_style()
    fig, axes = plt.subplots(1, 3, figsize=(14.5, 4.8))
    metric_specs = (
        ("mae", "MAE (звернень/добу)"),
        ("rmse", "RMSE (звернень/добу)"),
        ("wape", "WAPE (%)"),
    )

    x_pos = np.arange(len(MODEL_ORDER))
    labels = [MODEL_LABELS[m] for m in MODEL_ORDER]
    colors = [MODEL_COLORS[m] for m in MODEL_ORDER]

    for ax, (metric_key, ylabel) in zip(axes, metric_specs):
        means = []
        err_lo = []
        err_hi = []
        for m in MODEL_ORDER:
            val = float(evaluation_models[m]["test_metrics"][metric_key])
            ci = evaluation_models[m]["test_bootstrap_ci_95"][metric_key]
            means.append(val)
            err_lo.append(max(0.0, val - float(ci["ci_low"])))
            err_hi.append(max(0.0, float(ci["ci_high"]) - val))

        bars = ax.bar(
            x_pos,
            means,
            yerr=[err_lo, err_hi],
            capsize=5,
            color=colors,
            alpha=0.9,
            edgecolor="#1F2937",
            linewidth=0.6,
        )
        top_limit = max(m + h for m, h in zip(means, err_hi))
        for bar, val, hi in zip(bars, means, err_hi):
            fmt = f"{val:.2f}%" if metric_key == "wape" else f"{val:.4f}"
            ax.text(
                bar.get_x() + bar.get_width() / 2,
                val + hi + top_limit * 0.03,
                fmt,
                ha="center",
                va="bottom",
                fontsize=8.5,
                fontweight="bold",
            )
        ax.set_ylim(0.0, top_limit * 1.18)
        ax.set_xticks(x_pos)
        ax.set_xticklabels(labels, rotation=18, ha="right", fontsize=8.5)
        ax.set_ylabel(ylabel)
        ax.set_title(metric_key.upper())

    fig.suptitle(
        "Графік 5. Порівняння 4 моделей на TEST із 95% day-block bootstrap CI (1 000 спільних ресемплів)",
        fontsize=12,
        fontweight="bold",
        y=1.03,
    )
    fig.tight_layout()
    _save_fig(fig, output_path)


def plot_06_hyperparameter_sensitivity(
    tuning_df: pd.DataFrame,
    output_path: Path,
) -> None:
    """Plot 6: Hyperparameter sensitivity on VAL_SELECT strictly from factual tuning_results.csv."""
    _apply_style()
    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(13.5, 5.2))

    # Panel A: LGBMRegressor objective vs (num_leaves, min_child_samples) at fixed lr=0.05, es=50
    lgbm_rows = tuning_df[tuning_df["model_id"] == "lightgbm"].copy()
    params_lgbm = lgbm_rows["hyperparameters_json"].apply(json.loads)
    lgbm_rows["objective"] = params_lgbm.apply(lambda d: d["objective"])
    lgbm_rows["combo"] = params_lgbm.apply(
        lambda d: f"leaves={d['num_leaves']}, min_child={d['min_child_samples']}"
    )

    objectives = ["regression", "poisson", "regression_l1"]
    combos = [
        "leaves=15, min_child=20",
        "leaves=15, min_child=50",
        "leaves=31, min_child=20",
        "leaves=31, min_child=50",
    ]
    combo_colors = ["#0EA5E9", "#38BDF8", "#6366F1", "#A855F7"]
    x = np.arange(len(objectives))
    width = 0.19
    for idx, (combo, color) in enumerate(zip(combos, combo_colors)):
        sub = lgbm_rows[lgbm_rows["combo"] == combo].set_index("objective")
        vals = [float(sub.loc[obj, "val_select_mae"]) for obj in objectives]
        offset = (idx - 1.5) * width
        bars = ax1.bar(x + offset, vals, width=width, label=combo, color=color, alpha=0.92)
        for bar, val in zip(bars, vals):
            ax1.text(
                bar.get_x() + bar.get_width() / 2,
                val + 0.008,
                f"{val:.3f}",
                ha="center",
                va="bottom",
                fontsize=7.2,
                rotation=90,
            )

    ax1.set_xticks(x)
    ax1.set_xticklabels(objectives)
    ax1.set_ylim(0.50, 0.84)
    ax1.set_title("LGBMRegressor: вплив objective, num_leaves і min_child_samples\n(фікс.: lr=0.05, early_stopping=50)")
    ax1.set_xlabel("Цільова функція objective")
    ax1.set_ylabel("VAL_SELECT MAE (звернень/добу)")
    ax1.legend(loc="upper right", fontsize=8)

    # Panel B: PoissonRegressor transform & alpha + RandomForest max_depth & max_features
    poisson_rows = tuning_df[tuning_df["model_id"] == "poisson"].copy()
    params_p = poisson_rows["hyperparameters_json"].apply(json.loads)
    poisson_rows["alpha"] = params_p.apply(lambda d: float(d["alpha"]))
    poisson_rows["transform"] = params_p.apply(lambda d: d["numeric_transform"])

    for transform, color, marker in (("raw", "#EF4444", "s"), ("log1p", "#0EA5E9", "o")):
        sub = poisson_rows[poisson_rows["transform"] == transform].sort_values("alpha")
        ax2.plot(
            sub["alpha"].astype(str),
            sub["val_select_mae"],
            marker=marker,
            linewidth=2.0,
            color=color,
            label=f"Poisson ({transform}, max_iter=500)",
        )

    rf_rows = tuning_df[tuning_df["model_id"] == "random_forest"].copy()
    params_rf = rf_rows["hyperparameters_json"].apply(json.loads)
    rf_rows["max_depth"] = params_rf.apply(lambda d: int(d["max_depth"]))
    rf_rows["min_samples_leaf"] = params_rf.apply(lambda d: int(d["min_samples_leaf"]))
    rf_rows["max_features"] = params_rf.apply(lambda d: str(d["max_features"]))
    rf_best_mae = float(rf_rows["val_select_mae"].min())
    rf_worst_mae = float(rf_rows["val_select_mae"].max())
    ax2.axhspan(
        rf_best_mae,
        rf_worst_mae,
        color="#F59E0B",
        alpha=0.18,
        label=f"RandomForest (8 конф., n_est=150): MAE {rf_best_mae:.3f}–{rf_worst_mae:.3f}",
    )

    ax2.set_title("PoissonRegressor: вплив log1p і alpha (та діапазон RF)")
    ax2.set_xlabel("Регуляризація alpha (PoissonRegressor)")
    ax2.set_ylabel("VAL_SELECT MAE (звернень/добу)")
    ax2.legend(loc="center right", fontsize=8)

    fig.suptitle(
        "Графік 6. Чутливість якості до гіперпараметрів на VAL_SELECT (за tuning_results.csv)",
        fontsize=12,
        fontweight="bold",
        y=1.02,
    )
    fig.tight_layout()
    _save_fig(fig, output_path)


def plot_07_error_analysis_by_popularity(
    error_analysis: dict[str, Any],
    output_path: Path,
) -> None:
    """Plot 7: TEST MAE and RMSE across TRAIN-defined popularity segments (including Top-10)."""
    _apply_style()
    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(13.5, 5.2))

    x = np.arange(len(SEGMENT_ORDER))
    seg_labels = [SEGMENT_LABELS_UK[s] for s in SEGMENT_ORDER]
    width = 0.2

    for ax, metric_key, title, ylabel in (
        (ax1, "mae", "MAE за сегментами популярності (шкала log)", "MAE на TEST (звернень/добу)"),
        (ax2, "rmse", "RMSE за сегментами популярності (шкала log)", "RMSE на TEST (звернень/добу)"),
    ):
        for idx, model_id in enumerate(MODEL_ORDER):
            seg_data = error_analysis["by_model"][model_id]["by_popularity_segment"]
            vals = [float(seg_data[s][metric_key]) for s in SEGMENT_ORDER]
            offset = (idx - 1.5) * width
            bars = ax.bar(
                x + offset,
                vals,
                width=width,
                color=MODEL_COLORS[model_id],
                label=MODEL_LABELS[model_id],
                alpha=0.9,
            )
            for bar, val in zip(bars, vals):
                ax.text(
                    bar.get_x() + bar.get_width() / 2,
                    val * 1.07,
                    f"{val:.2f}",
                    ha="center",
                    va="bottom",
                    fontsize=7.2,
                    rotation=90,
                )
        ax.set_yscale("log")
        all_vals = [
            float(error_analysis["by_model"][m]["by_popularity_segment"][s][metric_key])
            for m in MODEL_ORDER
            for s in SEGMENT_ORDER
        ]
        ax.set_ylim(top=max(all_vals) * 2.4)
        ax.set_xticks(x)
        ax.set_xticklabels(seg_labels, rotation=15, ha="right", fontsize=8.5)
        ax.set_title(title)
        ax.set_ylabel(ylabel)
        ax.legend(loc="upper left", fontsize=8)

    fig.suptitle(
        "Графік 7. Аналіз помилок на TEST за сегментами популярності (визначено виключно за TRAIN)",
        fontsize=12,
        fontweight="bold",
        y=1.02,
    )
    fig.tight_layout()
    _save_fig(fig, output_path)


def plot_08_error_analysis_by_weekday_date(
    error_analysis: dict[str, Any],
    output_path: Path,
) -> None:
    """Plot 8: TEST MAE by weekday and by calendar date alongside total daily demand."""
    _apply_style()
    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(14, 5.2))

    # Panel A: MAE by weekday (Mon..Sun)
    wd_indices = list(range(7))
    for model_id in MODEL_ORDER:
        wd_map = error_analysis["by_model"][model_id]["by_weekday"]
        vals = [float(wd_map[str(wd)]["mae"]) for wd in wd_indices]
        ax1.plot(
            WEEKDAY_LABELS_UK,
            vals,
            marker="o",
            linewidth=2.0,
            color=MODEL_COLORS[model_id],
            label=MODEL_LABELS[model_id],
        )
    ax1.set_title("Помилка MAE за днями тижня (TEST)")
    ax1.set_xlabel("День тижня")
    ax1.set_ylabel("MAE на TEST (звернень/добу)")
    ax1.legend(loc="upper right", fontsize=8.5)

    # Panel B: Daily MAE across 14 calendar dates of TEST + total daily demand bars
    dates = sorted(error_analysis["by_model"]["lightgbm"]["by_date"].keys())
    short_dates = [d[5:] for d in dates]
    daily_demand = [
        float(error_analysis["by_model"]["lightgbm"]["by_date"][d]["actual_sum"]) for d in dates
    ]

    ax2_twin = ax2.twinx()
    ax2_twin.bar(
        short_dates,
        daily_demand,
        color="#CBD5E1",
        alpha=0.45,
        label="Сумарний попит доби (права вісь)",
    )
    ax2_twin.set_ylabel("Сумарний попит за добу (звернень)", color="#475569")
    ax2_twin.spines["top"].set_visible(False)

    for model_id in MODEL_ORDER:
        d_map = error_analysis["by_model"][model_id]["by_date"]
        vals = [float(d_map[d]["mae"]) for d in dates]
        ax2.plot(
            short_dates,
            vals,
            marker="o",
            linewidth=1.9,
            color=MODEL_COLORS[model_id],
            label=MODEL_LABELS[model_id],
            zorder=5,
        )
    ax2.set_zorder(ax2_twin.get_zorder() + 1)
    ax2.patch.set_visible(False)
    ax2.set_title("Динаміка добової MAE по календарних датах TEST")
    ax2.set_xlabel("Календарна дата TEST (2026, MM-DD)")
    ax2.set_ylabel("MAE за добу (звернень/добу)")
    ax2.tick_params(axis="x", rotation=40, labelsize=8)
    lines1, labels1 = ax2.get_legend_handles_labels()
    lines2, labels2 = ax2_twin.get_legend_handles_labels()
    ax2.legend(lines1 + lines2, labels1 + labels2, loc="upper left", fontsize=7.5)

    fig.suptitle(
        "Графік 8. Аналіз помилок на TEST за днями тижня та календарними датами",
        fontsize=12,
        fontweight="bold",
        y=1.02,
    )
    fig.tight_layout()
    _save_fig(fig, output_path)
