"""Verify E06 refits, summarize variability and bootstrap shared TEST dates."""
from importlib.metadata import version
import json
from pathlib import Path
import math

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

from experiments.e06_refit import SEEDS, OUT, digest, write
from experiments.ml_cache import BASELINE, METHODS, verified_file
from ml.metrics import evaluate_predictions

labels={BASELINE:"Persistence","poisson":"Poisson","random_forest":"Random Forest","lightgbm":"LightGBM"}
keys=["date","image_id"]
pairs=[]
results=[]
reference=None
test=0
frozen=json.loads(verified_file("model_manifest.json").read_text(encoding="utf-8"))
data_manifest=json.loads(verified_file("prepared/data_manifest.json").read_text(encoding="utf-8"))
for seed in SEEDS:
    run=OUT/f"seed-{seed}"
    manifest=json.loads((run/"manifest.json").read_text())
    assert manifest["seed"]==seed and manifest["train_raw_requests"]==59392
    assert manifest["partitions"]["train"]["n_rows"]==49000
    assert all(v["sha256"]==data_manifest["splits"][name]["sha256"] for name,v in manifest["partitions"].items())
    metrics=json.loads((run/"metrics.json").read_text())
    frame=pd.read_csv(run/"test-predictions.csv",dtype={"date":str},float_precision="round_trip")
    assert set(frame["seed"])=={seed} and len(frame)==56000 and len(metrics)==4
    pivot=frame.pivot(index=keys,columns="model_id",values="prediction").loc[:,list(METHODS)]
    target=frame.pivot(index=keys,columns="model_id",values="target_count").loc[:,list(METHODS)]
    if not target.eq(target[BASELINE],axis=0).all().all() or pivot.isna().any().any():
        raise RuntimeError("Methods have inconsistent TEST cases")
    y=target[BASELINE]
    if reference is None:
        reference=y
    else:
        pd.testing.assert_series_equal(y,reference)
    test=len(y)
    assert test==14000
    errors=pivot.sub(y,axis=0).abs()
    pairs.append(errors.sub(errors[BASELINE],axis=0).groupby("date").mean())
    for item in metrics:
        method=item["model_id"]
        observed=evaluate_predictions(y.to_numpy(),pivot[method].to_numpy(),apply_postprocess=False)
        for k in ("mae","rmse","wape"):
            assert math.isclose(item[k],observed[k],rel_tol=1e-12,abs_tol=1e-12),(seed,method,k)
        if item["artifact"]:
            assert digest(run/item["artifact"])==item["artifact_sha256"]
            assert item["hyperparameters"]==frozen["models"][method]["hyperparameters"]
        assert item["fit_sec"]<=600 and item["batch_1000_sec"]<=5
        results.append({k:v for k,v in item.items() if k not in ("hyperparameters","artifact_sha256","artifact")})

metrics=pd.DataFrame(results)
metrics.to_csv(OUT/"refit-metrics.csv",index=False,mode="x")
summaries=[]
for method in METHODS:
    group=metrics[metrics["model_id"]==method]
    for metric in ("mae","rmse","wape","fit_sec","batch_1000_sec"):
        x=group[metric].to_numpy()
        summaries.append(dict(model_id=method,metric=metric,n=len(x),mean=float(x.mean()),median=float(np.median(x)),
                              sd=float(x.std(ddof=1)),minimum=float(x.min()),maximum=float(x.max())))
pd.DataFrame(summaries).to_csv(OUT/"refit-summary.csv",index=False,mode="x")

# Average over fitted variants before resampling. The resampling unit stays the original TEST day.
daily=sum(pairs)/len(pairs)
assert len(daily)==14
rng=np.random.default_rng(42)
estimates=[]
for span in (1,2,3):
    starts=rng.integers(0,len(daily)-span+1,(10000,int(np.ceil(len(daily)/span))))
    draw=(starts[...,None]+np.arange(span)).reshape(10000,-1)[:,:len(daily)]
    for method in METHODS[1:]:
        vector=daily[method].to_numpy()
        sample=vector[draw].mean(axis=1)
        low,high=np.quantile(sample,(.025,.975))
        estimates.append(dict(model_id=method,contrast="MAE(refit)-MAE(Persistence)",block_days=span,test_days=14,
                              fitted_seeds=5,resamples=10000,bootstrap_seed=42,point=float(vector.mean()),
                              lower=float(low),upper=float(high)))
pd.DataFrame(estimates).to_csv(OUT/"bootstrap-refits.csv",index=False,mode="x")
archived=Path("/results/lab402-stats-final.json")
old=json.loads(archived.read_text(encoding="utf-8"))["E06"]
pd.DataFrame(old).to_csv(OUT/"bootstrap-frozen.csv",index=False,mode="x")

fig,axes=plt.subplots(1,3,figsize=(14,4.7),layout="constrained")
fig.suptitle("E06 · розкид метрик п’яти повторних прогонів на тому самому TEST",fontweight="bold")
for ax,metric,title in zip(axes,("mae","rmse","wape"),("MAE, звернень","RMSE, звернень","WAPE, %")):
    runs=[metrics.loc[metrics["model_id"]==method,metric].to_numpy() for method in METHODS]
    ax.boxplot(runs,tick_labels=[labels[x] for x in METHODS],showfliers=False,
               medianprops={"color":"#b45309","linewidth":1.7})
    for i,arr in enumerate(runs,1):
        ax.scatter(i+np.linspace(-.14,.14,len(arr)),arr,color="#1e40af",s=13,zorder=3)
    ax.set_ylabel(title)
    ax.tick_params(axis="x",rotation=22)
    ax.grid(axis="y",alpha=.22)
for ext in ("png","svg"):
    with (OUT/f"G07-refits.{ext}").open("xb") as file:
        fig.savefig(file,format=ext,dpi=240)
plt.close(fig)

write(OUT/"analysis.json",{"seeds":SEEDS,"training_runs":5,"test_sets":1,"test_rows":test,"test_days":14,
      "full_train_rows":49000,"full_train_requests":59392,"early_stopping":"original VAL_SELECT for LightGBM",
      "fit_seconds_max":float(metrics["fit_sec"].max()),"batch_1000_seconds_max":float(metrics["batch_1000_sec"].max()),
      "prediction_rows":test*len(METHODS)*len(SEEDS),"summary":summaries,
      "paired_block_bootstrap":estimates,"frozen_bootstrap_source_sha256":digest(archived),
      "matplotlib_version":version("matplotlib"),"source_sha256":digest(Path(__file__))})
print("E06: 5 seeds, 20 model rows, 280000 verified prediction rows, 14 shared test days")
