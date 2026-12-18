"""Summaries and figures from measured rows. Pilot and measurement sets stay separate."""
import argparse
from collections import Counter, defaultdict
from decimal import Decimal
import csv
import json
import math
from pathlib import Path
import statistics

from .common import read_samples


def percentile(values, proportion):
    ordered = sorted(values)
    return ordered[max(0, math.ceil(len(ordered)*proportion)-1)] if ordered else None


def load_summary(rows, window):
    measured = [r for r in rows if r.get("phase") == "measurement"]
    ok = [r for r in measured if r["status"] == "ok"]
    elapsed = [r["elapsed_ms"] for r in ok]
    return {"clients": measured[0]["clients"] if measured else None,
            "seconds": window, "attempts": len(measured), "successes": len(ok),
            "success_req_s": len(ok)/window, "attempt_req_s": len(measured)/window,
            "error_rate": (len(measured)-len(ok))/max(1, len(measured)),
            "p50_ms": percentile(elapsed, 0.50), "p95_ms": percentile(elapsed, 0.95),
            "p99_ms": percentile(elapsed, 0.99),
            "ram": sum(r.get("storage_source") == "ram_cache" for r in ok),
            "sources": dict(Counter(r["storage_source"] for r in ok if r.get("storage_source"))),
            "errors": dict(Counter(r["error_kind"] for r in measured if r["status"] != "ok"))}


def _plot(directory, name, title, xlabel, ylabel, series, mode="line"):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    fig, axis = plt.subplots(figsize=(8, 4))
    if mode == "interval":
        for label, x, bounds in series:
            points, lows, highs = bounds
            points_plot, = axis.plot(x, points, "o", label=label)
            axis.vlines(x, lows, highs, color=points_plot.get_color())
        axis.axhline(0, color="grey", linewidth=1)
        axis.legend()
    elif mode == "box":
        values = [values for _, _, values in series]
        axis.boxplot(values, tick_labels=[group for group, _, _ in series], showmeans=True)
    else:
        for label, x, y in series:
            if mode == "bar":
                axis.bar(x, y, label=label)
            else:
                axis.plot(x, y, "o-" if mode == "line" else "o", label=label)
        axis.legend()
    axis.set(title=title, xlabel=xlabel, ylabel=ylabel)
    axis.tick_params(axis="x", labelrotation=15)
    axis.grid(alpha=0.25, axis="y")
    fig.tight_layout()
    fig.savefig(directory/f"{name}.png", dpi=160)
    plt.close(fig)


def summaries(sources, output):
    output.mkdir(parents=True, exist_ok=False)
    bundles = [(source, read_samples(source)) for source in sources]
    series = {row["series"] for _, rows in bundles for row in rows}
    if len(series) != 1:
        raise ValueError("Select exactly one kind of data, pilot or measurement")
    source_kind = next(iter(series))
    if any(json.loads((source/"outcome.json").read_text())["status"] != "ok" for source, _ in bundles):
        raise ValueError("Keep failed attempts in raw logs and select successful runs for graph assembly")
    rows = [r for _, data in bundles for r in data if r["status"] == "ok"]
    suffix = " (пілот)" if source_kind == "pilot" else ""
    grouped = defaultdict(list)
    for row in rows:
        grouped[row["experiment"]].append(row)
    report = {"series": source_kind, "run_ids": sorted({r["run_id"] for r in rows}), "load": []}
    for path, data in bundles:
        window_path = path/"window.json"
        if window_path.exists():
            summary = load_summary(data, json.loads(window_path.read_text())["seconds"])
            summary.update(run_id=path.name, architecture=next(
                (r.get("architecture", "evm") for r in data if r.get("phase") == "measurement"), "evm"))
            report["load"].append(summary)
    if grouped["E01"]:
        samples = defaultdict(list)
        for row in grouped["E01"]:
            if row.get("phase") == "sample":
                samples[row["operation"]].append(row["elapsed_ms"])
        report["hardhat"] = {name: {"n": len(values), "p95_ms": percentile(values, .95)}
                             for name, values in samples.items()}
        _plot(output, "G01", "Підтвердження в Hardhat"+suffix, "Операція", "Час, мс",
              [(name, [], values) for name, values in samples.items()], "box")
    for axis, x_label in (("input_bytes", "Байти вхідного рядка"), ("existing_records", "Кількість записів")):
        selected = defaultdict(list)
        for row in grouped["E03"]:
            if row.get("axis") == axis:
                selected[row["contract"]].append(row)
        if selected:
            x_key = "input_bytes" if axis == "input_bytes" else "preexisting_records"
            _plot(output, "G03-"+axis, "Витрати газу"+suffix, x_label, "Газ, одиниці",
                  [(name, [r[x_key] for r in vals], [r["gas_used"] for r in vals])
                   for name, vals in selected.items()], "points")
    if report["load"]:
        samples = report["load"]
        for key, name, title, unit in (("success_req_s", "G04-rate", "Пропускна здатність", "Запити/с"),
                                      ("p95_ms", "G04-p95", "Затримка P95", "Час, мс"),
                                      ("error_rate", "G05-errors", "Частка помилок", "Частка")):
            ys = [(label, [r["clients"] for r in samples if r["architecture"] == label and r[key] is not None],
                         [r[key] for r in samples if r["architecture"] == label and r[key] is not None])
                  for label in sorted({r["architecture"] for r in samples})]
            _plot(output, name, title+suffix, "Одночасні клієнти", unit, ys, "points")
        architecture = defaultdict(list)
        for r in samples:
            if r["p95_ms"] is not None:
                architecture[r["architecture"]].append(r["p95_ms"])
        if len(architecture) == 2:
            _plot(output, "G12", "P95 видачі за архітектурою"+suffix, "Архітектура", "Час, мс",
                  [(label, [], values) for label, values in architecture.items()], "box")
    phases = defaultdict(list)
    for row in grouped["E05"]:
        if row.get("phase") not in {"total", "fixture_mapping", "revoke"} and "elapsed_ms" in row:
            phases[row["phase"]].append(row["elapsed_ms"])
    if phases:
        _plot(output, "G06", "Фази головного сценарію"+suffix, "Фаза", "Медіана часу, мс",
              [("EVM", list(phases), [statistics.median(v) for v in phases.values()])], "bar")
    joined = [r for number in ("E05", "E10") for r in grouped[number] if r.get("phase") == "total"]
    if joined:
        architecture = defaultdict(list)
        for row in joined:
            architecture[row["architecture"]].append(row["elapsed_ms"])
        if len(architecture) == 2:
            _plot(output, "G11", "Повний сценарій за архітектурою"+suffix, "Архітектура", "Час, мс",
                  [(name, [], values) for name, values in architecture.items()], "box")
    paired = defaultdict(list)
    for row in grouped["E06"]:
        if row.get("block_days") == 1 and row.get("metric") == "mae":
            paired[row["repeat"]].append(row)
    if paired:
        contrasts = []
        for repeat, values in sorted(paired.items()):
            baseline = next(r["point_mae"] for r in values if r["model"] == "baseline_persistence")
            contrasts.append((f"Аналіз {repeat}", [r["model"] for r in values],
                              ([r["point_mae"]-baseline for r in values],
                               [r["ci_low"] for r in values], [r["ci_high"] for r in values])))
        _plot(output, "G07", "Парна різниця MAE та 95% інтервали"+suffix, "Метод",
              "Різниця MAE, звернення/добу", contrasts, "interval")
    specs = [
        ("E07", "noise", "G08", "Якість за рівнем спотворення", "level", "mae", "MAE, звернення/добу", None, None, None, None),
        ("E08", "learning", "G09", "Якість за обсягом навчання", "train_days", "mae", "MAE, звернення/добу", None, None, None, None),
        ("E08", "learning", "G19", "Час прогнозу 1000 зображень", "train_days", "predict_ms", "Час, мс", None, None, None, None),
        ("E09", "seasonal", "G10", "П’ять стратегій кешування (симуляція)", "strategy_id", "avg_latency_ms", "Час, мс", None, None, None, None),
        ("E09", "capacity", "G17", "Використання RAM з резервами", "sample_id", "max_total_bytes", "Байти", None, None, None, None),
    ]
    for exp, phase, label, title, x, y, unit, k1, v1, k2, v2 in specs:
        collections = defaultdict(lambda: defaultdict(list))
        for row in grouped[exp]:
            if row.get("phase") == phase and (not k1 or row.get(k1) == v1) and (not k2 or row.get(k2) == v2):
                collections[row.get("model", exp) if x != "model" else exp][row[x]].append(row[y])
        if collections:
            points = [(name, sorted(by_x), [statistics.median(by_x[k]) for k in sorted(by_x)])
                      for name, by_x in collections.items()]
            _plot(output, label, title+suffix, {"train_days": "Доби TRAIN", "level": "Частка спотворення",
                  "strategy_id": "Стратегія", "sample_id": "Контрольна точка", "model": "Метод"}[x], unit, points)

    for experiment, phase, label, title, x in (
            ("E11", "nfr05", "G13", "Захисні перевірки", "case"),
            ("E12", "independent_hash", "G18", "Звірка SHA-256", "variant")):
        selected = [r for r in rows if r["experiment"] == experiment and r.get("phase") == phase]
        if selected:
            counts = Counter(r[x] for r in selected)
            _plot(output, label, title+suffix, "Випадок", "Перевірки, кількість",
                  [(experiment, list(counts), list(counts.values()))], "bar")
    live = [r for r in grouped["E09"] if r.get("phase") == "live_source"]
    if live:
        by_path = defaultdict(list)
        for row in live:
            by_path[row["storage_source"]].append(row)
        _plot(output, "G15-local-storage", "Видача за джерелом"+suffix, "Розмір файлу, байти", "Час, мс",
              [(name, [r["byte_count"] for r in list_], [r["elapsed_ms"] for r in list_])
               for name, list_ in by_path.items()], "points")
    measurements = []
    fault_runs = {(r["run_id"].removesuffix("-after"), path.parent.parent) for path, data in bundles
                  for r in data if r.get("experiment") == "E13" and r.get("phase") == "after"}
    for run_id, directory in fault_runs:
        path = directory/f"{run_id}-recovery.json"
        if path.exists():
            measurements.append(json.loads(path.read_text(encoding="utf-8-sig")))
    if measurements:
        report["fault_recovery"] = sorted(measurements, key=lambda row: row["fault"])
        _plot(output, "G14", "Відновлення залежностей"+suffix, "Залежність", "Час, с",
              [("RTO", [r["fault"] for r in measurements], [r["rto_seconds"] for r in measurements])], "points")
    (output/"summary.json").write_text(json.dumps(report, ensure_ascii=False, indent=2)+"\n", encoding="utf-8")


def cost(quote_path, output):
    mix = {"registerImage": 3000, "setSale": 3000, "grantAccess": 3000, "buyAccess": 4500,
           "withdraw": 1500, "publishAudit": 1500, "download": 13500}
    rows = list(csv.DictReader(quote_path.open(encoding="utf-8", newline="")))
    for q in rows:
        if q["chain"] not in {"Ethereum Mainnet", "OP Mainnet"} or not q["source_url"].startswith("https://"):
            raise ValueError("Quote lacks network or source provenance")
        fee = int(q["gas_used"])*(int(q["base_fee_wei"])+int(q["priority_fee_wei"]))
        fee += int(q["l1_data_fee_wei"]) + int(q["operator_fee_wei"])
        q["wei_per_operation"] = fee
        q["monthly_count"] = mix[q["operation"]]
        q["monthly_network_wei"] = fee*q["monthly_count"]
        q["monthly_network_eur"] = Decimal(q["monthly_network_wei"])*Decimal(q["eth_eur"])/Decimal(10**18)
    if not rows:
        raise ValueError("No empirical quotes supplied")
    with output.open("x", encoding="utf-8", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    totals = defaultdict(Decimal)
    for row in rows:
        totals[(row["chain"], row["utc"], row["block"])] += row["monthly_network_eur"]
    grouped = defaultdict(list)
    for (chain, _, _), value in totals.items():
        grouped[chain].append(float(value))
    if all(len(estimates) == 1 for estimates in grouped.values()):
        _plot(output.parent, output.stem+"-G16", "Місячна мережева вартість, один ціновий зріз (пілот)",
              "Мережа", "Євро / 30 діб", [("Мережева комісія", list(grouped), [v[0] for v in grouped.values()])],
              "points")
    else:
        _plot(output.parent, output.stem+"-G16", "Місячна мережева вартість за ціновими зрізами",
              "Мережа", "Євро / 30 діб", [(chain, [], estimates) for chain, estimates in grouped.items()], "box")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    figures = sub.add_parser("figures")
    figures.add_argument("output", type=Path)
    figures.add_argument("sources", type=Path, nargs="+")
    prices = sub.add_parser("cost")
    prices.add_argument("quotes", type=Path)
    prices.add_argument("output", type=Path)
    args = parser.parse_args()
    if args.action == "figures":
        summaries(args.sources, args.output)
    else:
        cost(args.quotes, args.output)


if __name__ == "__main__":
    main()
