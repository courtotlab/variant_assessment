#!/usr/bin/env python3
"""
summarize_and_plot.py

Reads all "*_detail.csv" files written by compare_extraction.py, pools them,
and produces:
  - field_metrics.csv     per-field P/R/F1 (+ bootstrap 95% CI over papers), support
  - global_metrics.csv    macro- and micro-averaged P/R/F1 (+ CI)
  - fig_field_prf.png     dot plot of P/R/F1 per field with CIs
  - fig_heatmap_f1.png    F1 heatmap, field x group (group = filename prefix, e.g. gene_variant)
  - fig_count_scatter.png extracted vs ground truth for count fields
  - fig_presence_vs_exact.png  presence-detection F1 vs exact-match rate per field

Usage:
    python summarize_and_plot.py --eval_dir ../eval_results --out_dir ../eval_summary
    python summarize_and_plot.py --eval_dir ../eval_results --mismatch-as-fp   # strict scoring
"""

import argparse
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

N_BOOT = 2000
RNG = np.random.default_rng(0)


# ------------------------------------------------------------------ loading
def load_details(eval_dir, mismatch_as_fp):
    frames = []
    for p in sorted(Path(eval_dir).glob("*_detail.csv")):
        df = pd.read_csv(p)
        df["group"] = p.name[: -len("_detail.csv")]
        frames.append(df)
    if not frames:
        raise SystemExit(f"No *_detail.csv files found in {eval_dir}")
    d = pd.concat(frames, ignore_index=True)
    d["unit"] = d["group"] + "|" + d["paper"].astype(str)  # bootstrap unit = paper

    d["tp"] = (d["classification"] == "TP").astype(int)
    d["fp"] = (d["classification"] == "FP").astype(int)
    d["fn"] = (d["classification"] == "FN").astype(int)
    d["tn"] = (d["classification"] == "TN").astype(int)
    if mismatch_as_fp:
        # both positive but wrong value -> also a false positive
        d["fp"] += d["value_mismatch_while_both_positive"].astype(int)
    return d


# ------------------------------------------------------------------ metrics
def prf(tp, fp, fn):
    p = tp / (tp + fp) if (tp + fp) else np.nan
    r = tp / (tp + fn) if (tp + fn) else np.nan
    f = 2 * p * r / (p + r) if (p == p and r == r and (p + r) > 0) else np.nan
    return p, r, f


def boot_ci(per_unit, n_boot=N_BOOT):
    """per_unit: DataFrame indexed by unit with tp/fp/fn columns. Returns CI dict."""
    arr = per_unit[["tp", "fp", "fn"]].to_numpy()
    n = len(arr)
    if n == 0:
        return {k: (np.nan, np.nan) for k in ("precision", "recall", "f1")}
    idx = RNG.integers(0, n, size=(n_boot, n))
    sums = arr[idx].sum(axis=1)  # (n_boot, 3)
    tp, fp, fn = sums[:, 0], sums[:, 1], sums[:, 2]
    with np.errstate(divide="ignore", invalid="ignore"):
        p = np.where(tp + fp > 0, tp / (tp + fp), np.nan)
        r = np.where(tp + fn > 0, tp / (tp + fn), np.nan)
        f = np.where((p + r) > 0, 2 * p * r / (p + r), np.nan)
    q = lambda x: tuple(np.nanpercentile(x, [2.5, 97.5])) if np.isfinite(x).any() else (np.nan, np.nan)
    return {"precision": q(p), "recall": q(r), "f1": q(f)}


def field_metrics(d):
    rows = []
    for field, sub in d.groupby("field", sort=False):
        tp, fp, fn = sub.tp.sum(), sub.fp.sum(), sub.fn.sum()
        p, r, f = prf(tp, fp, fn)
        ci = boot_ci(sub.groupby("unit")[["tp", "fp", "fn"]].sum())
        rows.append({
            "field": field, "field_type": sub.field_type.iloc[0],
            "n_papers": sub.unit.nunique(),
            "support_pos": int(sub.gt_positive.sum()),  # papers where truth is positive
            "TP": tp, "FP": fp, "FN": fn, "TN": sub.tn.sum(),
            "precision": p, "recall": r, "f1": f,
            "precision_lo": ci["precision"][0], "precision_hi": ci["precision"][1],
            "recall_lo": ci["recall"][0], "recall_hi": ci["recall"][1],
            "f1_lo": ci["f1"][0], "f1_hi": ci["f1"][1],
            "exact_match_rate": sub.exact_match.mean(),
        })
    return pd.DataFrame(rows)


def global_metrics(d, fm):
    # micro: pooled counts
    tp, fp, fn = d.tp.sum(), d.fp.sum(), d.fn.sum()
    mp, mr, mf = prf(tp, fp, fn)
    ci = boot_ci(d.groupby("unit")[["tp", "fp", "fn"]].sum())
    # macro: mean of per-field metrics (fields with undefined metric are skipped)
    rows = [
        {"average": "micro", "precision": mp, "recall": mr, "f1": mf,
         "f1_lo": ci["f1"][0], "f1_hi": ci["f1"][1]},
        {"average": "macro", "precision": fm.precision.mean(), "recall": fm.recall.mean(),
         "f1": fm.f1.mean(), "f1_lo": np.nan, "f1_hi": np.nan},
    ]
    return pd.DataFrame(rows)


# -------------------------------------------------------------------- plots
def plot_field_prf(fm, out):
    fm = fm.sort_values("f1", ascending=True).reset_index(drop=True)
    fig, ax = plt.subplots(figsize=(15, 0.5 * len(fm) + 1.5))
    y = np.arange(len(fm))
    for off, col, marker in ((-0.2, "precision", "o"), (0, "recall", "s"), (0.2, "f1", "D")):
        err = np.array([fm[col] - fm[col + "_lo"], fm[col + "_hi"] - fm[col]])
        err = np.nan_to_num(np.clip(err, 0, None))
        ax.errorbar(fm[col], y + off, xerr=err, fmt=marker, capsize=2, label=col)
    ax.set_yticks(y)
    ax.set_yticklabels([f"{f}  (n+={s})" for f, s in zip(fm.field, fm.support_pos)])
    ax.set_xlim(0, 1.02)
    ax.set_xlabel("Score")
    ax.set_title("Per-field performance")
    ax.tick_params(labelsize=16)
    ax.legend(loc="lower right")
    ax.grid(axis="x", alpha=0.3)
    fig.tight_layout()
    fig.savefig(out, dpi=200)
    plt.close(fig)


def plot_heatmap(d, out):
    rows = []
    for (field, group), sub in d.groupby(["field", "group"]):
        rows.append({"field": field, "group": group, "f1": prf(sub.tp.sum(), sub.fp.sum(), sub.fn.sum())[2]})
    piv = pd.DataFrame(rows).pivot(index="field", columns="group", values="f1")
    fig, ax = plt.subplots(figsize=(1 + 0.8 * piv.shape[1], 0.5 * piv.shape[0] + 1.5))
    im = ax.imshow(piv.to_numpy(dtype=float), vmin=0, vmax=1, cmap="viridis", aspect="auto")
    ax.set_xticks(range(piv.shape[1]))
    ax.set_xticklabels(piv.columns, rotation=45, ha="right")
    ax.set_yticks(range(piv.shape[0]))
    ax.set_yticklabels(piv.index)
    for i in range(piv.shape[0]):
        for j in range(piv.shape[1]):
            v = piv.iat[i, j]
            ax.text(j, i, "n/a" if pd.isna(v) else f"{v:.2f}", ha="center", va="center",
                    color="white" if (pd.isna(v) or v < 0.6) else "black", fontsize=8)
    fig.colorbar(im, ax=ax, label="F1 (n/a = no positives)")
    ax.set_title("F1 by field and group")
    fig.savefig(out, dpi=200, bbox_inches="tight")
    plt.close(fig)


def _num(s):
    return pd.to_numeric(s.astype(str).str.extract(r"(-?\d+\.?\d*)")[0], errors="coerce").fillna(0)


def plot_count_scatter(d, out):
    c = d[d.field_type == "count"].copy()
    if c.empty:
        return
    c["gt_num"], c["pred_num"] = _num(c.ground_truth), _num(c.extracted)
    fields = list(c.field.unique())
    ncol = min(3, len(fields))
    nrow = int(np.ceil(len(fields) / ncol))
    fig, axes = plt.subplots(nrow, ncol, figsize=(4 * ncol, 4 * nrow), squeeze=False)
    for ax, field in zip(axes.ravel(), fields):
        s = c[c.field == field]
        jit = lambda x: x + RNG.normal(0, 0.08, len(x))
        ax.scatter(jit(s.gt_num), jit(s.pred_num), alpha=0.5, s=15)
        m = max(s.gt_num.max(), s.pred_num.max(), 1)
        ax.plot([0, m], [0, m], "k--", lw=1)
        ax.set_title(field, fontsize=9)
        ax.set_xlabel("ground truth")
        ax.set_ylabel("extracted")
    for ax in axes.ravel()[len(fields):]:
        ax.axis("off")
    fig.suptitle("Count fields: extracted vs ground truth (jittered; missing = 0)")
    fig.tight_layout()
    fig.savefig(out, dpi=200)
    plt.close(fig)


def plot_presence_vs_exact(fm, out):
    # presence-only F1: both positive counts as TP regardless of value
    fm = fm.sort_values("f1").reset_index(drop=True)
    fig, ax = plt.subplots(figsize=(15, 0.4 * len(fm) + 1.5))
    y = np.arange(len(fm))
    ax.barh(y - 0.2, fm.f1, height=0.4, label="F1 (scoring as configured)")
    ax.barh(y + 0.2, fm.exact_match_rate, height=0.4, label="exact-match rate (incl. TN)")
    ax.set_yticks(y)
    ax.set_yticklabels(fm.field)
    ax.set_xlim(0, 1)
    ax.legend(loc="lower right", fontsize=16)
    ax.tick_params(labelsize=16)
    ax.set_title("F1 vs exact-match rate per field")
    ax.grid(axis="x", alpha=0.3)
    fig.tight_layout()
    fig.savefig(out, dpi=200)
    plt.close(fig)


# --------------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--eval_dir", default="../eval_results")
    ap.add_argument("--out_dir", default="../eval_summary")
    ap.add_argument("--mismatch-as-fp", action="store_true",
                    help="also count both-positive-but-wrong-value cases as FP (strict scoring)")
    a = ap.parse_args()

    out = Path(a.out_dir)
    out.mkdir(parents=True, exist_ok=True)

    d = load_details(a.eval_dir, a.mismatch_as_fp)
    fm = field_metrics(d)
    gm = global_metrics(d, fm)

    fm.to_csv(out / "field_metrics.csv", index=False)
    gm.to_csv(out / "global_metrics.csv", index=False)

    plot_field_prf(fm, out / "fig_field_prf.png")
    plot_heatmap(d, out / "fig_heatmap_f1.png")
    plot_count_scatter(d, out / "fig_count_scatter.png")
    plot_presence_vs_exact(fm, out / "fig_presence_vs_exact.png")

    pd.set_option("display.width", 200)
    print(fm[["field", "n_papers", "support_pos", "precision", "recall", "f1", "f1_lo", "f1_hi"]]
          .round(3).to_string(index=False))
    print()
    print(gm.round(3).to_string(index=False))
    print(f"\nWrote outputs to {out}/")


if __name__ == "__main__":
    main()
