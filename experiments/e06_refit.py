"""Five isolated refits of the frozen configurations on the original temporal splits."""
import argparse
import hashlib
from importlib.metadata import version
import json
import os
from pathlib import Path
import platform
from time import perf_counter

import joblib
import lightgbm as lgb
import numpy as np
import pandas as pd

from experiments.ml_cache import BASELINE, METHODS, verified_file
from ml.evaluate import predict_raw_and_postprocessed
from ml.metrics import evaluate_predictions
from ml.train import (build_lightgbm, build_poisson_pipeline, build_random_forest,
                      extract_features_and_target, predict_baseline)

SEEDS=(42,43,44,45,46)
OUT=Path("/results/e06-refits")


def digest(path):
    with path.open("rb") as file:
        return hashlib.file_digest(file,"sha256").hexdigest()


def write(path, data):
    with path.open("x", encoding="utf-8") as file:
        json.dump(data,file,indent=2,ensure_ascii=False,allow_nan=False)
        file.write("\n")


def predictions(method, model, features):
    if method==BASELINE:
        raw=predict_baseline(features)
        return raw,raw
    return predict_raw_and_postprocessed(method,model,features)


def train(seed):
    models_file=verified_file("model_manifest.json")
    manifest=json.loads(models_file.read_text(encoding="utf-8"))
    data_manifest=verified_file("prepared/data_manifest.json")
    prepared=json.loads(data_manifest.read_text(encoding="utf-8"))
    splits={}
    frames={}
    previous_date=None
    for name in ("train","val_select","val_cal","test"):
        path=verified_file("prepared/"+name+".csv")
        info=prepared["splits"][name]
        frame=pd.read_csv(path,dtype={"date":str})
        first,last=frame["date"].min(),frame["date"].max()
        if (len(frame),first,last,digest(path))!=(info["n_rows"],info["start_date"],info["end_date"],info["sha256"]):
            raise RuntimeError(f"Frozen chronological partition differs: {name}")
        if (previous_date is not None and first<=previous_date) or frame[["image_id","date"]].duplicated().any():
            raise RuntimeError(f"Overlapping partition or duplicate case: {name}")
        previous_date=last
        splits[name]={key:info[key] for key in ("n_rows","n_dates","start_date","end_date","sha256")}
        frames[name]=frame
    x_train,y_train=extract_features_and_target(frames["train"])
    x_val,y_val=extract_features_and_target(frames["val_select"])
    x_test,y_test=extract_features_and_target(frames["test"])
    x_batch=x_test.loc[frames["test"]["date"].eq(splits["test"]["start_date"])]
    if len(x_train)!=49000 or int(y_train.sum())!=59392 or len(x_batch)!=1000 or len(x_test)!=14000:
        raise RuntimeError("The exact full TRAIN and TEST sizes are required")

    destination=OUT/f"seed-{seed}"
    destination.mkdir(parents=True,exist_ok=False)
    report={
        "seed":seed,"seed_protocol":SEEDS,"partitions":splits,"data_manifest_sha256":digest(data_manifest),
        "frozen_config_sha256":digest(models_file),"train_raw_requests":int(y_train.sum()),
        "feature_columns":list(x_train.columns),"execution":{"python":platform.python_version(),
            "platform":platform.platform(),"logical_cpu_affinity":sorted(os.sched_getaffinity(0)),
            "versions":{p:version(p) for p in ("lightgbm","scikit-learn","numpy","pandas","joblib")}},
        "fit_scope":"TRAIN only; VAL_SELECT only for LightGBM early stopping; VAL_CAL retained untouched",
        "timing":{"fit":"perf_counter around fit; includes LightGBM validation callbacks",
                  "inference":"first TEST date, exactly 1000 images, prediction and postprocessing"},
        "source_sha256":digest(Path(__file__)),
    }
    write(destination/"manifest.json",report)
    config=manifest["models"]
    metrics=[]
    outputs=[]
    factories={"poisson":build_poisson_pipeline,"random_forest":build_random_forest,"lightgbm":build_lightgbm}
    for method in METHODS:
        model=None
        fit_s=0.0
        actual_iterations=None
        hyper={}
        artifact=None
        if method!=BASELINE:
            chosen=config[method]
            hyper=dict(chosen["hyperparameters"])
            builder_args=dict(hyper)
            fit_args={}
            if method in ("random_forest","lightgbm"):
                builder_args["seed"]=seed
            if method=="lightgbm":
                patience=builder_args.pop("early_stopping_rounds")
                fit_args={"eval_X":(x_val,),"eval_y":(y_val,),"categorical_feature":["weekday"],
                          "callbacks":[lgb.early_stopping(patience,first_metric_only=True,verbose=False)]}
            model=factories[method](**builder_args)
            start=perf_counter()
            model.fit(x_train,y_train,**fit_args)
            fit_s=perf_counter()-start
            if method=="lightgbm":
                actual_iterations=int(model.best_iteration_ or hyper["n_estimators"])
            artifact=destination/(method+".joblib")
            joblib.dump(model,artifact)
        start=perf_counter()
        _,batch=predictions(method,model,x_batch)
        prediction_s=perf_counter()-start
        raw,point=predictions(method,model,x_test)
        if not (np.isfinite(raw).all() and np.isfinite(point).all() and len(batch)==1000):
            raise RuntimeError(f"Invalid prediction result: {method}")
        definition=evaluate_predictions(y_test,point,apply_postprocess=False)
        ids=frames["test"][["image_id","date"]].copy()
        ids["model_id"],ids["seed"],ids["target_count"]=method,seed,y_test
        ids["prediction_raw"],ids["prediction"]=raw,point
        outputs.append(ids)
        metrics.append({"seed":seed,"model_id":method,
                        "config_id":"lag1" if method==BASELINE else config[method]["config_id"],
                        "hyperparameters":hyper,"fitted_iterations":actual_iterations,
                        "seed_used_in_fit":seed if method in ("random_forest","lightgbm") else None,
                        "fit_sec":fit_s,"batch_1000_sec":prediction_s,**definition,
                        "artifact":artifact.name if artifact else None,"artifact_sha256":digest(artifact) if artifact else None})
    pd.concat(outputs,ignore_index=True).to_csv(destination/"test-predictions.csv",index=False,
                                               mode="x",float_format="%.17g")
    write(destination/"metrics.json",metrics)
    print(f"E06 refit seed={seed}, 49,000 TRAIN rows and 14,000 shared TEST cases")


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seed",type=int,required=True,choices=SEEDS)
    train(parser.parse_args().seed)
