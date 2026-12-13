"""Final result tables for the written report (reads data/runs, writes CSVs).

  python -m analysis.final_tables [--out analysis/results]

Method, in short:

* The unit of analysis is a RUN (the same fault hits every instance, so instances
  are not independent replicates). A run's detection time for an arm is the
  earliest time any of its instances raised that arm's alarm.
* Every arm uses the same causal rule: it fires at the timestamp of the k-th
  consecutive positive sample (it cannot know the future). Detection delay is
  measured from the fault onset recorded in the run manifest; alarms that fire
  before onset are counted separately as false alarms.
* Arm 1 (CloudWatch-style): the fault's signal averaged over 60 s buckets, one
  breaching period, firing at the end of the bucket (no ingestion delay is
  assumed, which favours this arm).
  Arm 2 (high-resolution threshold): the same signal at native 2 s resolution.
  Arm 3 (Isolation Forest): sustained anomaly on the engineered trend features.
* Two sessions were collected with different app builds, so each session's model
  is trained on that session's own quiet baseline.
"""

import argparse
import glob
import json
import os

import numpy as np
import pandas as pd
from sklearn.ensemble import IsolationForest
from sklearn.impute import SimpleImputer
from sklearn.pipeline import Pipeline

from agent.features import DEFAULT_SIGNALS, build_features, load_raw
from model.model import Detector

from .stats import bootstrap_ci

RUNS_DIR = "data/runs"
METRICS_DIR = "data/runs/metrics"
CONTAMINATION = 0.02
HEADLINE_K = 3
K_VALUES = (1, 2, 3)
SEEDS = (0, 1, 2, 3, 4)

# Reactive signal per fault: gauge thresholds are held fixed (round values chosen
# before looking at detection times); error faults alarm on any new error.
FAULTS = {
    # session A (abrupt faults)
    "cpu_stress":    {"session": "20261024", "kind": "gauge",   "metric": "cpu_percent",          "thr": 70.0, "k": 3},
    "db_block_hard": {"session": "20261024", "kind": "counter", "metric": "app_errors_total",     "thr": 1.0,  "k": 1},
    "db_reboot":     {"session": "20261024", "kind": "counter", "metric": "app_errors_total",     "thr": 1.0,  "k": 1},
    "instance_kill": {"session": "20261024", "kind": "counter", "metric": "app_errors_total",     "thr": 1.0,  "k": 1},
    # session B (gradual faults)
    "ramp_cpu":      {"session": "20261025", "kind": "gauge",   "metric": "cpu_percent",          "thr": 40.0, "k": 3},
    "pool_fill":     {"session": "20261025", "kind": "gauge",   "metric": "app_pool_utilization", "thr": 0.5,  "k": 3},
    "mem_leak":      {"session": "20261025", "kind": "gauge",   "metric": "mem_percent",          "thr": 80.0, "k": 3},
}
ABRUPT = ("cpu_stress", "db_block_hard", "db_reboot", "instance_kill")
GRADUAL = ("ramp_cpu", "pool_fill", "mem_leak")


# ---------------------------------------------------------------- helpers
def fire_time(ts, mask, k, start_epoch=None, end_epoch=None):
    """Timestamp of the k-th consecutive True sample, using samples in
    [start_epoch, end_epoch); None if it never happens."""
    run = 0
    for t, flag in zip(ts, mask):
        if start_epoch is not None and t < start_epoch:
            continue
        if end_epoch is not None and t >= end_epoch:
            break
        run = run + 1 if flag else 0
        if run >= k:
            return float(t)
    return None


def reactive_mask(raw, spec):
    if spec["kind"] == "gauge":
        return (raw[spec["metric"]].to_numpy() >= spec["thr"])
    increments = raw[spec["metric"]].diff().fillna(0).to_numpy()
    return increments >= spec["thr"]


def cloudwatch_fire(raw, spec, start_epoch, end_epoch=None):
    """Coarse arm: 60 s buckets, one breaching period, fires at bucket end."""
    sub = raw[raw["ts_epoch"] >= start_epoch]
    if end_epoch is not None:
        sub = sub[sub["ts_epoch"] < end_epoch]
    if sub.empty:
        return None
    s = sub.set_index(pd.to_datetime(sub["ts_epoch"], unit="s", utc=True))
    if spec["kind"] == "gauge":
        agg = s[spec["metric"]].resample("60s").mean()
        hit = agg >= spec["thr"]
    else:
        inc = raw[spec["metric"]].diff().fillna(0)
        inc.index = pd.to_datetime(raw["ts_epoch"], unit="s", utc=True)
        agg = inc[inc.index >= s.index[0]].resample("60s").sum()
        hit = agg >= spec["thr"]
    for ts, flag in hit.items():
        if flag:
            return ts.timestamp() + 60.0
    return None


def load_manifests():
    out = []
    for p in sorted(glob.glob(os.path.join(RUNS_DIR, "*.json"))):
        m = json.load(open(p, encoding="utf-8"))
        files = sorted(glob.glob(os.path.join(METRICS_DIR, f"{m['run_id']}__*.jsonl")))
        m["files"] = files
        m["session"] = m["run_id"].split("-")[-1][:8]
        out.append(m)
    return out


def baseline_features(session):
    """Feature frames, one per instance, for the session's quiet baseline."""
    files = sorted(glob.glob(os.path.join(METRICS_DIR, f"baseline-{session}T*__*.jsonl")))
    return [build_features(f) for f in files]


def raw_variant_columns(feats):
    return [c for c in DEFAULT_SIGNALS if c in feats.columns]


class RawVariant:
    """Same model family, but fed only the raw instantaneous signals (no trend
    features) - the ablation that tests whether the engineered features matter."""

    def __init__(self, seed=42):
        self.seed = seed

    def _matrix(self, feats):
        X = feats[self.cols].copy()
        X["app_unreachable"] = feats["app_latency_p95_ms"].isna().astype(int)
        return X

    def fit(self, feats):
        self.cols = raw_variant_columns(feats)
        self.pipe = Pipeline([
            ("impute", SimpleImputer(strategy="median")),
            ("iforest", IsolationForest(n_estimators=200, contamination=CONTAMINATION,
                                        random_state=self.seed)),
        ]).fit(self._matrix(feats))
        return self

    def is_anomaly(self, feats):
        X = self._matrix(feats).reindex(columns=list(self.pipe[0].feature_names_in_), fill_value=0.0)
        return self.pipe.predict(X) == -1


def train(session, kind="full", seed=42):
    feats = pd.concat(baseline_features(session), ignore_index=True)
    if kind == "full":
        return Detector(contamination=CONTAMINATION, random_state=seed).fit(feats)
    return RawVariant(seed).fit(feats)


# ---------------------------------------------------------------- per-run evaluation
def evaluate_run(manifest, spec, detectors, k_values=K_VALUES):
    """Run-level detection delays (seconds after onset) for every arm."""
    onset = manifest["fault_onset_epoch"]
    end = manifest["run_ended_epoch"] + 5
    series = []
    for f in manifest["files"]:
        raw = load_raw(f)
        series.append((raw, build_features(f)))

    def earliest(values):
        vals = [v for v in values if v is not None]
        return min(vals) if vals else None

    res = {"run_id": manifest["run_id"], "fault": manifest["fault"], "series": len(series)}

    # reactive arms
    hi = earliest(fire_time(r["ts_epoch"], reactive_mask(r, spec), spec["k"], start_epoch=onset)
                  for r, _ in series)
    cw = earliest(cloudwatch_fire(r, spec, onset) for r, _ in series)
    res["highres_delay"] = None if hi is None else hi - onset
    res["cloudwatch_delay"] = None if cw is None else cw - onset
    hi_pre = earliest(fire_time(r["ts_epoch"], reactive_mask(r, spec), spec["k"], end_epoch=onset)
                      for r, _ in series)
    res["highres_prefire"] = hi_pre is not None

    # model arms
    for name, det in detectors.items():
        for k in k_values:
            post = earliest(fire_time(ft["ts_epoch"], det.is_anomaly(ft), k, start_epoch=onset)
                            for _, ft in series)
            pre = earliest(fire_time(ft["ts_epoch"], det.is_anomaly(ft), k, end_epoch=onset)
                           for _, ft in series)
            res[f"{name}_k{k}_delay"] = None if post is None else post - onset
            res[f"{name}_k{k}_prefire"] = pre is not None
    return res


def summarise(df, arm_cols, label_col="fault"):
    rows = []
    for fault, g in df.groupby(label_col, sort=False):
        row = {"fault": fault, "runs": len(g)}
        for col in arm_cols:
            d = g[col].dropna()
            row[f"{col}_detected"] = f"{len(d)}/{len(g)}"
            row[f"{col}_mean"] = round(float(d.mean()), 2) if len(d) else None
            row[f"{col}_std"] = round(float(d.std(ddof=1)), 2) if len(d) > 1 else (0.0 if len(d) == 1 else None)
        rows.append(row)
    return pd.DataFrame(rows)


def lead_summary(df, reactive_col, model_col, group_col="fault"):
    """Lead time = reactive delay - model delay (positive: model earlier), over
    runs where both arms fired. Bootstrap CI over runs."""
    rows = []
    groups = list(df.groupby(group_col, sort=False)) + [("ALL", df)]
    for name, g in groups:
        both = g.dropna(subset=[reactive_col, model_col])
        leads = (both[reactive_col] - both[model_col]).tolist()
        ci = bootstrap_ci(leads)
        rows.append({
            "fault": name, "runs": len(g), "paired_runs": ci["n"],
            "lead_mean": None if ci["mean"] is None else round(ci["mean"], 2),
            "lead_std": None if ci["std"] is None else round(ci["std"], 2),
            "ci_low": None if ci["ci_low"] is None else round(ci["ci_low"], 2),
            "ci_high": None if ci["ci_high"] is None else round(ci["ci_high"], 2),
            "model_earlier": int(sum(1 for v in leads if v > 0)),
            "tie": int(sum(1 for v in leads if v == 0)),
            "model_later": int(sum(1 for v in leads if v < 0)),
        })
    return pd.DataFrame(rows)


# ---------------------------------------------------------------- false-positive study
def episodes(flags, k):
    run = n = 0
    for f in flags:
        run = run + 1 if f else 0
        if run == k:
            n += 1
    return n


def false_positive_table():
    rows = []
    for session in ("20261024", "20261025"):
        frames = baseline_features(session)
        train_parts, test_parts = [], []
        for ft in frames:
            cut = int(len(ft) * 0.7)
            train_parts.append(ft.iloc[:cut])
            # The last 5 samples (10 s) are the moment the load generator stops: a
            # genuine change in the system, not a false alarm, so they are excluded.
            test_parts.append(ft.iloc[cut:len(ft) - 5])
        for kind in ("full", "raw"):
            train_df = pd.concat(train_parts, ignore_index=True)
            det = (Detector(contamination=CONTAMINATION, random_state=42) if kind == "full"
                   else RawVariant(42)).fit(train_df)
            flagged = total = eps = 0
            seconds = 0.0
            for t in test_parts:
                flags = det.is_anomaly(t)
                flagged += int(flags.sum())
                total += len(flags)
                eps += episodes(flags, HEADLINE_K)
                seconds += float(t["ts_epoch"].iloc[-1] - t["ts_epoch"].iloc[0])
            rows.append({"session": session, "features": kind, "heldout_samples": total,
                         "flagged": flagged, "flag_rate": round(flagged / total, 4),
                         f"alarm_episodes_k{HEADLINE_K}": eps,
                         "heldout_seconds": round(seconds, 0)})
    return pd.DataFrame(rows)


# ---------------------------------------------------------------- data quality
def carryover_table(manifests):
    """For gradual runs, how often does the latency window ALREADY read over 200 ms
    before the run has produced traffic of its own (stale window from the last run)?"""
    rows = []
    for m in manifests:
        if m["fault"] not in GRADUAL or not m["files"]:
            continue
        first = [load_raw(f)["app_latency_p95_ms"].iloc[0] for f in m["files"]]
        rows.append({"run_id": m["run_id"], "fault": m["fault"],
                     "first_p95_ms": round(float(np.nanmax(first)), 1),
                     "stale_over_200ms": bool(np.nanmax(first) >= 200.0)})
    return pd.DataFrame(rows)


def dataset_table(manifests):
    rows = []
    by = {}
    for m in manifests:
        by.setdefault((m["fault"], m["session"]), []).append(m)
    for (fault, _session), ms in by.items():
        samples = 0
        series = 0
        dts = []
        for m in ms:
            for f in m["files"]:
                r = load_raw(f)
                samples += len(r)
                series += 1
                dts.append(float(r["ts_epoch"].diff().median()))
        dur = [m["run_ended_epoch"] - m["run_started_epoch"] for m in ms]
        rows.append({"fault": "baseline (normal)" if fault == "none" else fault,
                     "session": ms[0]["session"], "runs": len(ms), "instance_series": series,
                     "samples": samples, "median_interval_s": round(float(np.median(dts)), 2),
                     "mean_run_duration_s": round(float(np.mean(dur)), 1)})
    return pd.DataFrame(rows)


def startup_diagnostic(manifests, detector):
    """Do the model's alarms on gradual runs reflect the fault developing, or the
    start of the run (low load, unlike the baseline)? If the k=1 alarm sits at the
    very first usable sample, the run start itself is what is being flagged."""
    rows = []
    for m in manifests:
        if m["fault"] not in GRADUAL:
            continue
        for f in m["files"]:
            ft = build_features(f)
            flags = detector.is_anomaly(ft)
            first = float(ft["ts_epoch"].iloc[0])
            t1 = fire_time(ft["ts_epoch"], flags, 1)
            t3 = fire_time(ft["ts_epoch"], flags, HEADLINE_K)
            rows.append({"fault": m["fault"], "run_id": m["run_id"],
                         "first_usable_row_s": round(first - m["run_started_epoch"], 1),
                         "k1_alarm_after_first_row_s": None if t1 is None else round(t1 - first, 1),
                         "k3_alarm_after_first_row_s": None if t3 is None else round(t3 - first, 1)})
    df = pd.DataFrame(rows)
    df["k1_at_first_row"] = df["k1_alarm_after_first_row_s"] <= 2.0
    out = (df.groupby("fault").agg(series=("run_id", "size"),
                                   k1_alarm_within_2s_of_first_row=("k1_at_first_row", "sum"),
                                   k3_alarm_median_after_first_row_s=("k3_alarm_after_first_row_s", "median"))
           .reset_index())
    total = {"fault": "ALL", "series": len(df),
             "k1_alarm_within_2s_of_first_row": int(df["k1_at_first_row"].sum()),
             "k3_alarm_median_after_first_row_s": float(df["k3_alarm_after_first_row_s"].median())}
    return pd.concat([out, pd.DataFrame([total])], ignore_index=True)


def plateau_diagnostic(manifests, detectors):
    """How does each model treat the sustained plateau of the CPU-stress fault?"""
    counts = {"pre-onset": [0, 0, 0], "stress plateau": [0, 0, 0], "after stress": [0, 0, 0]}
    for m in manifests:
        if m["fault"] != "cpu_stress":
            continue
        for f in m["files"]:
            ft = build_features(f)
            t = ft["ts_epoch"].to_numpy()
            phase = np.where(t < m["fault_onset_epoch"], "pre-onset",
                             np.where(t <= m["fault_offset_epoch"], "stress plateau", "after stress"))
            full = detectors["model"].is_anomaly(ft)
            raw = detectors["raw"].is_anomaly(ft)
            for name in counts:
                sel = phase == name
                counts[name][0] += int(sel.sum())
                counts[name][1] += int(full[sel].sum())
                counts[name][2] += int(raw[sel].sum())
    return pd.DataFrame([{"phase": k, "samples": v[0], "flagged_full_features": v[1],
                          "flagged_raw_features": v[2]} for k, v in counts.items()])


# ---------------------------------------------------------------- main
def main():
    parser = argparse.ArgumentParser(description="Final result tables for the report")
    parser.add_argument("--out", default="analysis/results")
    args = parser.parse_args()
    os.makedirs(args.out, exist_ok=True)

    manifests = [m for m in load_manifests() if m["fault"] in FAULTS and m["files"]]
    dataset_table(load_manifests()).to_csv(os.path.join(args.out, "dataset_summary.csv"), index=False)
    carryover_table(manifests).to_csv(os.path.join(args.out, "latency_window_carryover.csv"), index=False)
    false_positive_table().to_csv(os.path.join(args.out, "false_positives.csv"), index=False)

    detectors = {s: {"model": train(s, "full"), "raw": train(s, "raw")} for s in ("20261024", "20261025")}

    run_rows = []
    for m in manifests:
        spec = FAULTS[m["fault"]]
        run_rows.append(evaluate_run(m, spec, detectors[spec["session"]]))
    runs = pd.DataFrame(run_rows)
    runs["experiment"] = runs["fault"].map(lambda f: "abrupt" if f in ABRUPT else "gradual")
    runs.to_csv(os.path.join(args.out, "run_level_delays.csv"), index=False)

    startup_diagnostic(manifests, detectors["20261025"]["model"]).to_csv(
        os.path.join(args.out, "gradual_startup_diagnostic.csv"), index=False)
    plateau_diagnostic(manifests, detectors["20261024"]).to_csv(
        os.path.join(args.out, "cpu_plateau_diagnostic.csv"), index=False)

    prefire_cols = ["highres_prefire"] + [f"model_k{k}_prefire" for k in K_VALUES] + \
                   [f"raw_k{k}_prefire" for k in K_VALUES]
    (runs[runs["experiment"] == "abrupt"].groupby("fault", sort=False)[prefire_cols].sum()
     .assign(runs=runs[runs["experiment"] == "abrupt"].groupby("fault", sort=False).size())
     .reset_index().to_csv(os.path.join(args.out, "abrupt_prefire_alarms.csv"), index=False))

    arm_cols = ["cloudwatch_delay", "highres_delay"] + [f"model_k{k}_delay" for k in K_VALUES]
    for exp in ("abrupt", "gradual"):
        sub = runs[runs["experiment"] == exp]
        summarise(sub, arm_cols).to_csv(os.path.join(args.out, f"{exp}_delay_summary.csv"), index=False)
        lead_summary(sub, "highres_delay", f"model_k{HEADLINE_K}_delay").to_csv(
            os.path.join(args.out, f"{exp}_lead_model_vs_highres.csv"), index=False)
        lead_summary(sub, "cloudwatch_delay", "highres_delay").to_csv(
            os.path.join(args.out, f"{exp}_lead_highres_vs_cloudwatch.csv"), index=False)
        lead_summary(sub, "cloudwatch_delay", f"model_k{HEADLINE_K}_delay").to_csv(
            os.path.join(args.out, f"{exp}_lead_model_vs_cloudwatch.csv"), index=False)
        lead_summary(sub, "highres_delay", f"raw_k{HEADLINE_K}_delay").to_csv(
            os.path.join(args.out, f"{exp}_lead_rawmodel_vs_highres.csv"), index=False)

    # sensitivity to the persistence rule k
    sens = []
    for exp in ("abrupt", "gradual"):
        sub = runs[runs["experiment"] == exp]
        for k in K_VALUES:
            ls = lead_summary(sub, "highres_delay", f"model_k{k}_delay")
            allrow = ls[ls["fault"] == "ALL"].iloc[0].to_dict()
            allrow.update({"experiment": exp, "k": k})
            sens.append(allrow)
    pd.DataFrame(sens).to_csv(os.path.join(args.out, "sensitivity_k.csv"), index=False)

    # seed stability of the headline model arm
    seed_rows = []
    for seed in SEEDS:
        dets = {s: {"model": train(s, "full", seed=seed)} for s in ("20261024", "20261025")}
        for m in manifests:
            spec = FAULTS[m["fault"]]
            r = evaluate_run(m, spec, dets[spec["session"]], k_values=(HEADLINE_K,))
            seed_rows.append({"seed": seed, "fault": m["fault"], "run_id": m["run_id"],
                              "model_delay": r.get(f"model_k{HEADLINE_K}_delay"),
                              "highres_delay": r["highres_delay"]})
    seeds_df = pd.DataFrame(seed_rows)
    seeds_df["lead"] = seeds_df["highres_delay"] - seeds_df["model_delay"]
    per_seed = (seeds_df.groupby(["seed", "fault"])["lead"].mean().reset_index()
                .groupby("fault")["lead"].agg(["mean", "std"]).round(2).reset_index())
    per_seed.to_csv(os.path.join(args.out, "seed_stability.csv"), index=False)

    print("wrote tables to", args.out)


if __name__ == "__main__":
    main()
