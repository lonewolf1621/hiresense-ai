"""Does weighting nice-to-have skills lower help? Does the experience gap carry signal?

For each candidate PREFERRED_WEIGHT (1.0 = old behaviour: every skill counts the
same) the production score (matcher.match) is computed on a 2,000-pair TRAIN
sample and on the full TEST split; the weight is chosen on TRAIN only.

The experience check is informational in the app (not part of the score); this
also reports how often the job states years, how often a gap is flagged, and
the ROC-AUC a small gap penalty would have, for the record.

    pip install -r requirements.txt "datasets>=2.19,<3" "pyarrow==16.1.0" scikit-learn scipy
    python benchmarks/required_experiment.py --out benchmarks/results
"""
from __future__ import annotations

import argparse
import json
import random
import sys
import time
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.services import matcher  # noqa: E402

LABELS = {"No Fit": 0, "Potential Fit": 1, "Good Fit": 2}
WEIGHTS = [1.0, 0.75, 0.5, 0.25]
GAP_PENALTIES = [0, 5, 10]
N_TRAIN = 2000


def score_rows(rows):
    scores = {w: [] for w in WEIGHTS}
    gaps, asked, y = [], [], []
    for r in rows:
        for w in WEIGHTS:  # embeddings are cached, so the repeats are cheap
            matcher.PREFERRED_WEIGHT = w
            res = matcher.match(r["resume_text"], r["job_description_text"])
            scores[w].append(res["match_score"])
        exp = res["experience"]
        gaps.append(exp["gap"])
        asked.append(exp["required_years"] is not None)
        y.append(LABELS[r["label"]])
    return {w: np.array(v) for w, v in scores.items()}, np.array(gaps), np.array(asked), np.array(y)


def main():
    from datasets import load_dataset
    from sklearn.metrics import roc_auc_score
    from scipy.stats import spearmanr

    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="benchmarks/results")
    args = ap.parse_args()
    ds = load_dataset("cnamuangtoun/resume-job-description-fit")
    train = list(ds["train"])
    random.Random(0).shuffle(train)
    train, test = train[:N_TRAIN], list(ds["test"])
    if not matcher.embedder.load():
        print("WARNING: embeddings unavailable, lexical fallback in use", flush=True)

    res = {"n_train_sample": len(train), "n_test": len(test), "weights": {}, "experience": {}}
    t0 = time.time()
    tr_s, tr_gap, tr_asked, tr_y = score_rows(train)
    te_s, te_gap, te_asked, te_y = score_rows(test)
    print(f"scored in {time.time() - t0:.0f}s", flush=True)

    for w in WEIGHTS:
        res["weights"][str(w)] = {
            "train_auc_fit_vs_nofit": round(roc_auc_score(tr_y > 0, tr_s[w]), 4),
            "test_auc_fit_vs_nofit": round(roc_auc_score(te_y > 0, te_s[w]), 4),
            "test_auc_good_vs_nofit": round(roc_auc_score(te_y[te_y != 1] == 2, te_s[w][te_y != 1]), 4),
            "test_spearman": round(float(spearmanr(te_s[w], te_y).correlation), 4),
        }
    best = max(WEIGHTS, key=lambda w: res["weights"][str(w)]["train_auc_fit_vs_nofit"])
    res["chosen_on_train"] = best

    for name, gap, asked, y, s in (("train", tr_gap, tr_asked, tr_y, tr_s[best]),
                                   ("test", te_gap, te_asked, te_y, te_s[best])):
        e = {"share_jobs_stating_years": round(float(asked.mean()), 4),
             "share_pairs_flagged_gap": round(float(gap.mean()), 4),
             "gap_rate_no_fit": round(float(gap[y == 0].mean()), 4),
             "gap_rate_fit": round(float(gap[y > 0].mean()), 4)}
        for p in GAP_PENALTIES:
            e[f"auc_with_gap_penalty_{p}"] = round(roc_auc_score(y > 0, s - p * gap), 4)
        res["experience"][name] = e

    print("RESULT " + json.dumps(res), flush=True)
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    (out / "required_experiment.json").write_text(json.dumps(res, indent=2))


if __name__ == "__main__":
    main()
