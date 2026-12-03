"""
consolidate_results.py

Consolidates the metrics from the evaluation of the pipeline's extraction performance
by grouping the fields and calculating precision, recall and F1-scores for the groups
"""

import pandas as pd
from pathlib import Path

def safe_division(a, b):
    """
    Function for safe division in case the divisor is zero
    """
    return a / b if b != 0 else pd.NA

def combine_field_summaries(eval_dir:str):
    folder_eval = Path(eval_dir)

    print(folder_eval)

    # Get all CSV files in the directory and then concatenate all the files in a single dataframe
    # Add the source_file column to be able to check the source file for each row
    dataframes = []
    for file in folder_eval.iterdir():
        if "field_summary" in file.name:
            df = pd.read_csv(file)
            df["source_file"] = file.name
            dataframes.append(df)

    full_dataset = pd.concat(dataframes, ignore_index=True)

    # Now I can group by the field column and sum the counts
    columns_to_sum = ["n_papers", "TP", "FP", "FN", "TN"]
    grouped = full_dataset.groupby("field", as_index=False)[columns_to_sum].sum()

    # And recalculate the precision, recall and F1
    grouped["precision"] = grouped.apply(lambda r: safe_division(r['TP'], r['TP'] + r['FP']), axis = 1)
    grouped["recall"] = grouped.apply(lambda r: safe_division(r['TP'], r['TP'] + r['FN']), axis = 1)
    grouped["f1_score"] = grouped.apply(
        lambda r: safe_division(2 * r['precision'] * r['recall'], r['precision'] + r['recall'])
        if pd.notna(r['precision']) and pd.notna(r['recall']) else pd.NA,
        axis = 1
    )

    output_file = folder_eval / "aggregated_results.csv"
    grouped.to_csv(output_file, index=False)

combine_field_summaries("../eval_results")



