"""Which embedding model, and which way of combining signals, predicts fit best?

Dataset: cnamuangtoun/resume-job-description-fit (Hugging Face; no licence stated,
so it is downloaded at run time and never stored here).

For every candidate model small enough for a 512 MB free server:
  * the production score, computed exactly as the live app does (matcher.match)
  * single similarity signals (from feature_experiment.features)
  * a logistic regression over all signals, fitted on TRAIN only, with a
    resume-grouped 5-fold check on TRAIN and a TEST score on resumes that never
    appear in TRAIN (train and test share some resumes)
  * resident memory after loading the model and embedding throughput

Everything is reported once on TEST; model choice is made on TRAIN numbers.

    pip install -r requirements.txt "datasets>=2.19,<3" "pyarrow==16.1.0" scikit-learn scipy
    python benchmarks/model_experiment.py --out benchmarks/results
"""
from __future__ import annotations

import argparse
import json
import random
import resource
import sys
import time
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.services import matcher  # noqa: E402
from benchmarks.feature_experiment import FEATURES, LABELS, features  # noqa: E402

MODELS = [
    "sentence-transformers/all-MiniLM-L6-v2",   # current production model
    "BAAI/bge-small-en-v1.5",
    "snowflake/snowflake-arctic-embed-xs",
    "snowflake/snowflake-arctic-embed-s",
    "jinaai/jina-embeddings-v2-small-en",
]
N_TRAIN = 2000


def rss_mb() -> float:
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024


def run_model(name, train, test):
    from sklearn.linear_model import LogisticRegression
    from sklearn.metrics import roc_auc_score
    from sklearn.model_selection import GroupKFold
    from sklearn.pipeline import make_pipeline
    from sklearn.preprocessing import StandardScaler
    from scipy.stats import spearmanr

    matcher.MODEL_NAME = name
    matcher.embedder = matcher._Embedder()
    before = rss_mb()
    t0 = time.time()
    if not matcher.embedder.load():
        return {"error": matcher.embedder.error}
    load_s = time.time() - t0

    def build(rows):
        X, y, g = [], [], []
        for r in rows:
            f = features(r["resume_text"], r["job_description_text"])
            X.append([f[k] for k in FEATURES])
            y.append(LABELS[r["label"]])
            g.append(hash(r["resume_text"]))
        return np.array(X, float), np.array(y), np.array(g)

    t0 = time.time()
    Xtr, ytr, gtr = build(train)
    Xte, yte, gte = build(test)
    feat_s = time.time() - t0
    # Production score on test (embeddings are cached from the feature pass)
    prod = np.array([matcher.match(r["resume_text"], r["job_description_text"])["match_score"]
                     for r in test], float)

    single = {}
    for j, f in enumerate(FEATURES):
        if f.startswith(("sem_", "doc_")):
            single[f] = {"train_auc": round(roc_auc_score(ytr > 0, Xtr[:, j]), 4),
                         "test_auc": round(roc_auc_score(yte > 0, Xte[:, j]), 4)}

    lr = make_pipeline(StandardScaler(), LogisticRegression(max_iter=2000, C=1.0))
    cv = []
    for a, b in GroupKFold(n_splits=5).split(Xtr, ytr > 0, gtr):
        lr.fit(Xtr[a], ytr[a] > 0)
        cv.append(roc_auc_score(ytr[b] > 0, lr.predict_proba(Xtr[b])[:, 1]))
    lr.fit(Xtr, ytr > 0)
    p = lr.predict_proba(Xte)[:, 1]
    unseen = ~np.isin(gte, gtr)

    return {
        "load_seconds": round(load_s, 1),
        "rss_mb_after_load": round(rss_mb(), 0),
        "rss_mb_growth": round(rss_mb() - before, 0),
        "pairs_per_second": round((len(ytr) + len(yte)) / feat_s, 2),
        "production_score": {
            "test_auc_fit_vs_nofit": round(roc_auc_score(yte > 0, prod), 4),
            "test_auc_good_vs_nofit": round(roc_auc_score(yte[yte != 1] == 2, prod[yte != 1]), 4),
            "test_spearman": round(float(spearmanr(prod, yte).correlation), 4),
        },
        "single_signals": single,
        "logistic_regression": {
            "train_grouped_cv_auc": round(float(np.mean(cv)), 4),
            "train_grouped_cv_std": round(float(np.std(cv)), 4),
            "test_auc_fit_vs_nofit": round(roc_auc_score(yte > 0, p), 4),
            "test_auc_good_vs_nofit": round(roc_auc_score(yte[yte != 1] == 2, p[yte != 1]), 4),
            "test_spearman": round(float(spearmanr(p, yte).correlation), 4),
            "test_auc_unseen_resumes": round(roc_auc_score(yte[unseen] > 0, p[unseen]), 4),
            "n_test_unseen": int(unseen.sum()),
            "scaler_mean": dict(zip(FEATURES, np.round(lr[0].mean_, 6).tolist())),
            "scaler_scale": dict(zip(FEATURES, np.round(lr[0].scale_, 6).tolist())),
            "coef": dict(zip(FEATURES, np.round(lr[-1].coef_[0], 6).tolist())),
            "intercept": round(float(lr[-1].intercept_[0]), 6),
        },
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="benchmarks/results")
    ap.add_argument("--models", nargs="*", default=MODELS)
    args = ap.parse_args()

    from datasets import load_dataset
    ds = load_dataset("cnamuangtoun/resume-job-description-fit")
    train = list(ds["train"])
    random.Random(0).shuffle(train)
    train, test = train[:N_TRAIN], list(ds["test"])
    print(f"train sample {len(train)}  test {len(test)}", flush=True)

    res = {"n_train_sample": len(train), "n_test": len(test), "models": {}}
    for m in args.models:
        t0 = time.time()
        try:
            res["models"][m] = run_model(m, train, test)
        except Exception as e:  # keep going with the other models
            res["models"][m] = {"error": f"{type(e).__name__}: {e}"}
        r = res["models"][m]
        summary = {k: r[k] for k in ("production_score",) if k in r}
        if "logistic_regression" in r:
            lr = r["logistic_regression"]
            summary["lr"] = {k: lr[k] for k in ("train_grouped_cv_auc", "test_auc_fit_vs_nofit",
                                                  "test_auc_unseen_resumes")}
            summary["rss_mb"] = r["rss_mb_after_load"]
            summary["pairs_per_s"] = r["pairs_per_second"]
        print(f"MODEL {m} ({time.time() - t0:.0f}s): {json.dumps(summary or r)}", flush=True)

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    (out / "model_experiment.json").write_text(json.dumps(res, indent=2))
    print("RESULTS_JSON_START")
    print(json.dumps(res, indent=2))
    print("RESULTS_JSON_END")


if __name__ == "__main__":
    main()
