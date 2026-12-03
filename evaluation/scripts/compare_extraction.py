#!/usr/bin/env python3
"""
compare_extraction.py

Compares LLM-based extraction results (one JSON file per paper) against
ground-truth values stored in the "Literature" tab of an Excel workbook,
and reports per-field accuracy plus TP/FP/TN/FN, precision, recall and F1.

-----------------------------------------------------------------------
HOW MATCHING WORKS
-----------------------------------------------------------------------
Each JSON filename is expected to start with "<Author>_<Year>_<PMID>"
(e.g. "Battu_2015_25922843_2_pass_few_shot_COT_gpt-oss_120b.json").
The Excel "Literature" tab has one row per paper, with the reference
name in the first column, in the same "<Author>_<Year>_<PMID>" format
(header: "LMM data or Literature Reference (Format as Last_Year_PMID)").

COLLISION FALLBACK: if more than one Excel row (or more than one JSON
file) shares the same "<Author>_<Year>" key -- e.g. two different
"Smith_2015" papers with different PMIDs -- matching on Author_Year
alone would be ambiguous. In that situation the script automatically
falls back to requiring an exact full "<Author>_<Year>_<PMID>" match
for just the colliding group, and prints a warning naming the
colliding entries. Anything that isn't part of a collision still
matches on Author_Year as usual. If you'd rather *always* require an
exact full-string match, set MATCH_ON_FULL_KEY = True below.

-----------------------------------------------------------------------
HOW FIELDS ARE COMPARED
-----------------------------------------------------------------------
Every field is scored two ways:

1. EXACT MATCH  -- does the extracted value equal the ground-truth value
   (after light normalization: numeric coercion, case-insensitive text,
   list-as-set comparison for phenotypes, Y/N -> bool for functional data)?

2. PRESENCE / CLASSIFICATION (TP/FP/TN/FN) -- for count-like fields, a
   "positive" call means the field is non-zero / non-empty / non-null.
   This treats each field, for each paper, as a binary classifier output
   ("did the pipeline correctly detect that this signal was present in
   the paper, y/n") which is what lets us compute precision/recall/F1
   in a way that's meaningful across many different field types:
     - TP: ground truth positive AND extracted positive AND (optionally)
           values match exactly (see EXACT_MATCH_REQUIRED_FOR_TP below)
     - FP: ground truth negative (0/empty/null) but extracted positive
     - FN: ground truth positive but extracted negative (0/empty/null)
     - TN: both negative

   Fields that are inherently boolean (functional_data_mentioned) or
   categorical (race_ethnicity_*) are scored directly as
   match/mismatch and folded into the same TP/FP/TN/FN framework using
   "field says something notable / non-null" as the positive class.

   Scalar fields (count/bool/categorical) that come back from the JSON
   pipeline wrapped in a list (e.g. ["5"] instead of 5, or ["Y"] instead
   of "Y") are automatically unwrapped to their underlying value before
   comparison -- see _unwrap_list() below. A missing/empty scalar value
   on either side (an empty Excel cell, or a field the pipeline didn't
   extract) is treated as 0 for count fields, not as "unknown".

Everything is CONFIGURABLE in the FIELD_MAP below -- edit column names,
field types, or exclude fields you don't want auto-graded.
-----------------------------------------------------------------------
"""

import argparse
import json
import re
import sys
from collections import defaultdict
from pathlib import Path
import os

import openpyxl
import pandas as pd

# =========================================================================
# CONFIGURATION -- edit this section to match your conventions
# =========================================================================

HEADER_ROW = 6          # 1-indexed row in the sheet holding column headers
FIRST_DATA_ROW = 7      # 1-indexed row where per-paper data starts
MATCH_ON_FULL_KEY = False   # True = require exact "Author_Year_PMID" match

# If True, a count field only counts as a True Positive when the extracted
# value exactly equals ground truth (stricter). If False, TP only requires
# both to be "positive" (non-zero), regardless of exact value -- exact
# match is still reported separately either way.
EXACT_MATCH_REQUIRED_FOR_TP = True

# field_type options:
#   "count"       -> numeric, positive class = value > 0
#   "bool"        -> Y/N or True/False, positive class = True
#   "text_list"   -> JSON list of strings vs free-text excel cell,
#                    positive class = non-empty
#   "categorical" -> free text, exact case-insensitive match required,
#                    positive class = non-null/non-empty
FIELD_MAP = {
    "num_tested_probands":            {"excel_col": "# proband tested",              "type": "count"},
    "num_positive_het_probands":      {"excel_col": "# positive HET probands",       "type": "count"},
    "num_positive_hom_probands":      {"excel_col": "# positive HOM probands",       "type": "count"},
    "num_compound_or_double_hets":    {"excel_col": "# comp/double hets",            "type": "count"},
    "num_informative_meioses":        {"excel_col": "# informative meioses",         "type": "count"},
    "num_non_segregations":           {"excel_col": "# non-segregations",            "type": "count"},
    "num_control_chromosomes_tested": {"excel_col": "# control chrom tested",        "type": "count"},
    "num_positive_control_chromosomes": {"excel_col": "# positive control chrom",    "type": "count"},
    "positive_phenotypes":            {"excel_col": "positive proband phenotype(s)", "type": "text_list"},
    "functional_data_mentioned":      {"excel_col": "Functional Data (Y/N)",         "type": "bool"},
    # race_ethnicity_probands / race_ethnicity_controls have no direct
    # equivalent column in the sample sheet ("Race matches case?" asks a
    # different question -- whether race matches a reference population,
    # not what the race/ethnicity actually is). Left unmapped by default;
    # add an excel_col here if your sheet has a matching free-text column.
    # "race_ethnicity_probands": {"excel_col": "Race matches case?", "type": "categorical"},
    # "race_ethnicity_controls": {"excel_col": "Control race matches case?", "type": "categorical"},
}

PAPER_KEY_REGEX = re.compile(r"^([A-Za-z]+)_(\d{4})_(\d+)")

# =========================================================================
# HELPERS
# =========================================================================


def parse_paper_key(name: str):
    """Extract (author, year, pmid) from a filename or excel reference string."""
    m = PAPER_KEY_REGEX.match(name)
    if not m:
        return None
    author, year, pmid = m.groups()
    return author, year, pmid


def short_key(author, year):
    return f"{author}_{year}"


def full_key(author, year, pmid):
    return f"{author}_{year}_{pmid}"


def load_excel_ground_truth(xlsx_path):
    """Return dict: short_key -> list of {'full_key':.., 'pmid':.., field_json_name: value}
    (a list, rather than a single entry, so that Author_Year collisions --
    e.g. two different "Smith_2015" papers -- are preserved instead of one
    silently overwriting the other)."""
    wb = openpyxl.load_workbook(xlsx_path, data_only=True)
    sheets = ("Literature", "Publications")
    sheet_name = None
    for sheet in sheets:
        if sheet in wb.sheetnames:
            sheet_name = sheet

    if sheet_name is None:
        sys.exit(f"Literature/Publications sheet not found in {xlsx_path}. Available: {wb.sheetnames}")
    ws = wb[sheet_name]

    # Build column-name -> column-index map from the header row
    headers = {}
    for col in range(1, ws.max_column + 1):
        val = ws.cell(row=HEADER_ROW, column=col).value
        if val:
            headers[str(val).strip()] = col

    # Verify all configured excel_col names exist
    missing = [
        cfg["excel_col"]
        for cfg in FIELD_MAP.values()
        if cfg["excel_col"] not in headers
    ]
    if missing:
        print("WARNING: these configured Excel column names were not found "
              f"in the header row ({HEADER_ROW}) and will be skipped: {missing}")

    ref_col = 1  # "LMM data or Literature Reference" is column A

    ground_truth = defaultdict(list)
    row = FIRST_DATA_ROW
    while True:
        ref_val = ws.cell(row=row, column=ref_col).value
        # Stop at the first fully-blank row after data has started, or
        # when we hit a non-paper marker row (aggregate/summary rows).
        row_has_any_data = any(
            ws.cell(row=row, column=c).value not in (None, "")
            for c in range(1, ws.max_column + 1)
        )
        if not row_has_any_data:
            break
        if not ref_val or not PAPER_KEY_REGEX.match(str(ref_val).strip()):
            row += 1
            if row - FIRST_DATA_ROW > 2000:  # safety valve
                break
            continue

        author, year, pmid = parse_paper_key(str(ref_val).strip())
        entry = {"full_key": full_key(author, year, pmid), "pmid": pmid, "excel_row": row}
        for json_field, cfg in FIELD_MAP.items():
            col_idx = headers.get(cfg["excel_col"])
            entry[json_field] = ws.cell(row=row, column=col_idx).value if col_idx else None
        ground_truth[short_key(author, year)].append(entry)
        row += 1

    return dict(ground_truth)


def load_json_predictions(json_dir):
    """Return dict: short_key -> list of {'full_key':.., 'pmid':.., 'filename':.., field_json_name: value}
    (a list, for the same collision-safety reason as load_excel_ground_truth)."""
    predictions = defaultdict(list)
    for path in sorted(Path(json_dir).glob("*.json")):
        parsed = parse_paper_key(path.name)
        if not parsed:
            print(f"WARNING: could not parse paper key from filename, skipping: {path.name}")
            continue
        author, year, pmid = parsed
        with open(path) as f:
            raw = f.read()
        try:
            data = json.loads(raw)
            # Some files are JSON-encoded-as-a-string (double-encoded); handle that.
            if isinstance(data, str):
                data = json.loads(data)
        except json.JSONDecodeError as e:
            print(f"WARNING: could not parse JSON in {path.name}: {e}")
            continue

        entry = {"full_key": full_key(author, year, pmid), "pmid": pmid, "filename": path.name}
        for json_field in FIELD_MAP:
            entry[json_field] = data.get(json_field)
        predictions[short_key(author, year)].append(entry)
    return dict(predictions)


# --- normalization / comparison per field type -----------------------------

def _unwrap_list(v):
    """Collapse a list-wrapped scalar value (e.g. ["5"], ["Y"], ["Han Chinese"])
    down to a single usable value, for field types that are inherently
    scalar (count / bool / categorical) but may come back from the JSON
    pipeline wrapped in a list:
      - not a list -> returned unchanged
      - empty list, or list of only None/"" entries -> None
      - single remaining item -> that item
      - multiple remaining items -> joined into one "; "-separated string,
        since an inherently scalar field shouldn't have had more than one
        value in the first place, and this keeps the comparison honest
        (it won't spuriously match a ground-truth value that is only one
        of several extracted candidates).
    """
    if not isinstance(v, list):
        return v
    items = [x for x in v if x not in (None, "")]
    if not items:
        return None
    if len(items) == 1:
        return items[0]
    return "; ".join(str(x) for x in items)


def _to_number(v):
    v = _unwrap_list(v)
    if v is None or v == "":
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _to_bool(v):
    v = _unwrap_list(v)
    if v is None or v == "":
        return None
    if isinstance(v, bool):
        return v
    s = str(v).strip().lower()
    if s in ("y", "yes", "true", "1"):
        return True
    if s in ("n", "no", "false", "0"):
        return False
    return None


def _to_text_set(v):
    """Normalize a phenotype field (JSON list, or excel free text) into a
    lowercase set of comparable tokens for a loose overlap-based match."""
    if v is None or v == "":
        return set()
    if isinstance(v, list):
        items = v
    else:
        items = re.split(r"[;,]", str(v))
    return {re.sub(r"\s+", " ", str(item)).strip().lower() for item in items if str(item).strip()}


def evaluate_field(field_type, gt_raw, pred_raw):
    """Return dict with: gt_positive, pred_positive, exact_match, classification"""
    result = {"gt_display": gt_raw, "pred_display": pred_raw}

    if field_type == "count":
        gt = _to_number(gt_raw)
        pred = _to_number(pred_raw)
        # A missing scalar value -- an empty Excel cell, or a field the
        # pipeline didn't extract -- is treated as 0, not as "unknown",
        # so it can be compared and classified like any other count.
        gt_val = gt if gt is not None else 0.0
        pred_val = pred if pred is not None else 0.0
        gt_pos = gt_val > 0
        pred_pos = pred_val > 0
        exact = gt_val == pred_val

    elif field_type == "bool":
        gt = _to_bool(gt_raw)
        pred = _to_bool(pred_raw)
        gt_pos = bool(gt)
        pred_pos = bool(pred)
        exact = (gt == pred)

    elif field_type == "text_list":
        gt_set = _to_text_set(gt_raw)
        pred_set = _to_text_set(pred_raw)
        gt_pos = len(gt_set) > 0
        pred_pos = len(pred_set) > 0
        # exact-ish: non-empty overlap counts as a match when both non-empty;
        # both-empty also counts as a match.
        if not gt_set and not pred_set:
            exact = True
        elif gt_set and pred_set:
            exact = len(gt_set & pred_set) > 0
        else:
            exact = False

    elif field_type == "categorical":
        gt_u = _unwrap_list(gt_raw)
        pred_u = _unwrap_list(pred_raw)
        gt_s = (str(gt_u).strip().lower() if gt_u not in (None, "") else None)
        pred_s = (str(pred_u).strip().lower() if pred_u not in (None, "") else None)
        gt_pos = gt_s is not None
        pred_pos = pred_s is not None
        exact = (gt_s == pred_s)

    else:
        raise ValueError(f"Unknown field_type: {field_type}")

    if gt_pos and pred_pos:
        classification = "TP" if (not EXACT_MATCH_REQUIRED_FOR_TP or exact) else "FN"
        if EXACT_MATCH_REQUIRED_FOR_TP and not exact:
            # extracted *something* positive but wrong value -> count as both
            # a miss on the true signal (FN) and a spurious one (FP) is
            # arguably double-counting; we report it as FN with exact=False
            # and flag it distinctly via the 'value_mismatch' field below.
            classification = "FN"
    elif gt_pos and not pred_pos:
        classification = "FN"
    elif not gt_pos and pred_pos:
        classification = "FP"
    else:
        classification = "TN"

    result.update({
        "gt_positive": gt_pos,
        "pred_positive": pred_pos,
        "exact_match": exact,
        "classification": classification,
        "value_mismatch_while_both_positive": bool(gt_pos and pred_pos and not exact),
    })
    return result


def match_papers(ground_truth, predictions):
    """Pair up ground-truth entries with prediction entries.

    Returns (matched_pairs, unmatched_gt, unmatched_pred) where
    matched_pairs is a list of (label, gt_entry, pred_entry) tuples.

    Matching rule:
      - If a given short_key ("Author_Year") has exactly one Excel row
        AND exactly one JSON file, match them directly (the normal case).
      - If a short_key has more than one entry on either side (a
        collision -- e.g. two different "Smith_2015" papers), fall back
        to exact full_key ("Author_Year_PMID") matching *within that
        group only*, and warn about it. Any entries in the group that
        still can't be paired by exact full_key are reported as unmatched.
    """
    matched_pairs = []
    unmatched_gt = []
    unmatched_pred = []

    all_short_keys = set(ground_truth) | set(predictions)
    for skey in sorted(all_short_keys):
        gt_list = ground_truth.get(skey, [])
        pred_list = predictions.get(skey, [])

        if not gt_list:
            unmatched_pred.extend(pred_list)
            continue
        if not pred_list:
            unmatched_gt.extend(gt_list)
            continue

        if len(gt_list) == 1 and len(pred_list) == 1 and not MATCH_ON_FULL_KEY:
            matched_pairs.append((skey, gt_list[0], pred_list[0]))
            continue

        # Collision (or MATCH_ON_FULL_KEY forced): fall back to exact
        # full_key matching within this short_key group.
        if len(gt_list) > 1 or len(pred_list) > 1:
            print(f"WARNING: Author_Year collision on '{skey}' -- "
                  f"{len(gt_list)} Excel row(s) with full keys "
                  f"{[e['full_key'] for e in gt_list]}, "
                  f"{len(pred_list)} JSON file(s) with full keys "
                  f"{[e['full_key'] for e in pred_list]}. "
                  f"Falling back to exact Author_Year_PMID matching for this group.")

        gt_by_full = {e["full_key"]: e for e in gt_list}
        pred_by_full = {e["full_key"]: e for e in pred_list}
        for fkey in sorted(set(gt_by_full) & set(pred_by_full)):
            matched_pairs.append((fkey, gt_by_full[fkey], pred_by_full[fkey]))
        for fkey in sorted(set(gt_by_full) - set(pred_by_full)):
            unmatched_gt.append(gt_by_full[fkey])
        for fkey in sorted(set(pred_by_full) - set(gt_by_full)):
            unmatched_pred.append(pred_by_full[fkey])

    return matched_pairs, unmatched_gt, unmatched_pred


# =========================================================================
# MAIN
# =========================================================================

def run(excel_path, json_dir, out_prefix, eval_results_dir):
    ground_truth = load_excel_ground_truth(excel_path)
    predictions = load_json_predictions(json_dir)

    matched_pairs, unmatched_gt, unmatched_pred = match_papers(ground_truth, predictions)

    if unmatched_gt:
        print(f"NOTE: {len(unmatched_gt)} paper(s) in Excel have no matching JSON file: "
              f"{sorted(e['full_key'] for e in unmatched_gt)}")
    if unmatched_pred:
        print(f"NOTE: {len(unmatched_pred)} JSON file(s) have no matching row in Excel: "
              f"{sorted(e['full_key'] for e in unmatched_pred)}")

    if not matched_pairs:
        print("No papers matched between the Excel sheet and the JSON directory. "
                  "Check filename / reference-column formatting.")
        return

    detail_rows = []
    for key, gt_entry, pred_entry in matched_pairs:
        if gt_entry["pmid"] != pred_entry["pmid"]:
            print(f"WARNING: PMID mismatch for {key}: excel={gt_entry['pmid']} "
                  f"json={pred_entry['pmid']} (matched on Author_Year only)")

        for json_field, cfg in FIELD_MAP.items():
            if cfg["excel_col"] is None:
                continue
            gt_raw = gt_entry.get(json_field)
            pred_raw = pred_entry.get(json_field)
            res = evaluate_field(cfg["type"], gt_raw, pred_raw)
            detail_rows.append({
                "paper": key,
                "json_file": pred_entry["filename"],
                "field": json_field,
                "field_type": cfg["type"],
                "ground_truth": res["gt_display"],
                "extracted": res["pred_display"],
                "gt_positive": res["gt_positive"],
                "pred_positive": res["pred_positive"],
                "exact_match": res["exact_match"],
                "classification": res["classification"],
                "value_mismatch_while_both_positive": res["value_mismatch_while_both_positive"],
            })

    detail_df = pd.DataFrame(detail_rows)

    # ---- per-field summary metrics ----
    summary_rows = []
    for field in FIELD_MAP:
        sub = detail_df[detail_df["field"] == field]
        if sub.empty:
            continue
        tp = (sub["classification"] == "TP").sum()
        fp = (sub["classification"] == "FP").sum()
        fn = (sub["classification"] == "FN").sum()
        tn = (sub["classification"] == "TN").sum()
        precision = tp / (tp + fp) if (tp + fp) else float("nan")
        recall = tp / (tp + fn) if (tp + fn) else float("nan")
        f1 = (2 * precision * recall / (precision + recall)
              if (precision + recall) and precision == precision and recall == recall and (precision + recall) > 0
              else float("nan"))
        exact_match_rate = sub["exact_match"].mean()
        summary_rows.append({
            "field": field, "n_papers": len(sub),
            "TP": tp, "FP": fp, "FN": fn, "TN": tn,
            "precision": precision, "recall": recall, "f1": f1,
            "exact_match_rate": exact_match_rate,
        })
    summary_df = pd.DataFrame(summary_rows)

    # ---- overall (micro-averaged across all fields & papers) ----
    tp = (detail_df["classification"] == "TP").sum()
    fp = (detail_df["classification"] == "FP").sum()
    fn = (detail_df["classification"] == "FN").sum()
    tn = (detail_df["classification"] == "TN").sum()
    precision = tp / (tp + fp) if (tp + fp) else float("nan")
    recall = tp / (tp + fn) if (tp + fn) else float("nan")
    f1 = (2 * precision * recall / (precision + recall)
          if (precision + recall) and precision == precision and recall == recall
          else float("nan"))
    overall = pd.DataFrame([{
        "TP": tp, "FP": fp, "FN": fn, "TN": tn,
        "precision": precision, "recall": recall, "f1": f1,
        "exact_match_rate": detail_df["exact_match"].mean(),
        "n_papers_compared": len(matched_pairs),
    }])

    detail_path = f"{out_prefix}_detail.csv"
    summary_path = f"{out_prefix}_field_summary.csv"
    overall_path = f"{out_prefix}_overall_summary.csv"
    detail_df.to_csv(eval_results_dir+detail_path, index=False)
    summary_df.to_csv(eval_results_dir+summary_path, index=False)
    overall.to_csv(eval_results_dir+overall_path, index=False)

    print("\n=== Per-field summary ===")
    print(summary_df.to_string(index=False))
    print("\n=== Overall (micro-averaged) ===")
    print(overall.to_string(index=False))
    print(f"\nWrote: {detail_path}\n       {summary_path}\n       {overall_path}")

    return detail_df, summary_df, overall

def run_for_all_results(input_dir_path:str, results_dir_path:str):
    """
    Run the comparison for all genes and variants.
    The input and results directory must contain a dir for each gene, and each gene dir
    must contain a dir for each variant.
    From the input folder the Excel files with the gold standard will be used, and for
    the output the JSON files will be used.
    """
    genes_in = os.listdir(input_dir_path)
    genes_out = os.listdir(results_dir_path)
    
    for gene in genes_in:
        # Check if the gene exists in the output
        if gene in genes_out and gene[0] != ".":
            current_in_gene_dir = os.path.join(input_dir_path,gene)
            if os.path.isdir(current_in_gene_dir):
                # Get the variant folders from the gene
                variants_current_gene_in = os.listdir(current_in_gene_dir)
                for variant in variants_current_gene_in:
                    if variant[0] != ".":
                        in_variant_dir_path = os.path.join(current_in_gene_dir, variant)
                        folder_path = Path(in_variant_dir_path)
                        # Get the Excel file
                        excel_files = [str(file) for file in folder_path.glob("*.xl*")]
                        # Get the output directory for the current gene and variant
                        json_out_dir = os.path.join(results_dir_path,gene,variant)

                        # Run the comparison
                        run(excel_files[0],json_out_dir,gene+"_"+variant,'../eval_results/')


if __name__ == "__main__":
    """
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--excel", required=True, help="Path to the ground-truth Excel workbook")
    ap.add_argument("--json_dir", required=True, help="Directory containing extraction JSON files")
    ap.add_argument("--out_prefix", default="comparison_results", help="Prefix for output CSV files")
    args = ap.parse_args()
    run(args.excel, args.json_dir, args.out_prefix)
    """
    run_for_all_results("../../test_data", "../../test_out_data_new/2_pass/few_shot_COT/gpt-oss:120b")
