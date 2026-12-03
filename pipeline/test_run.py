from pathlib import Path
from .run_one_pass import structure_txt_to_json
import os
from dotenv import load_dotenv
import time
from paper_search import variant_validator as var_val
#from paper_search import alias_search_builder as alias_search
import subprocess

load_dotenv()

variant_results_dir = "./individual_test_results"

gene = 'ABCA4'
variant = 'c.514G_A'

filename = gene+"_"+variant

if not os.path.exists(variant_results_dir):
    os.mkdir(variant_results_dir)

start_time = time.perf_counter()

json_file_path = os.path.join(variant_results_dir, filename+"_indiv_test.json")
variant_in = gene+" "+variant
print(variant_in)

"""
variant_txt = var_val.generate_search_string(variant_in).search_string
if len(variant_txt.split()) <= 1:
    variant_txt = variant_txt.input_variant
print(variant_txt)
"""

#variant_txt = alias_search.generate_variant_search_assets(gene, variant)["llm_prompt"]
variant_txt = """
Extract all clinical, functional, and phenotypic evidence from the provided paper that refers specifically to the target variant below.

### Target Variant Identity & Known Aliases
- **Primary Gene Symbol:** ABCA4
- **Gene Aliases:** ABCR, ARMD2, CORD3, FFM, RMP, RP19, STGD, STGD1}, {ABC10
- **Coding HGVS (Full):** NM_000350.2:c.514G>A
- **Coding Shorthand:** 514G->A, 514G>A, c.514G>A
- **Protein HGVS (Full):** NP_000341.2:p.(G172S), NP_000341.2:p.(Gly172Ser)
- **Protein Shorthand (3-letter & 1-letter):** G172S, Gly172Ser, p.G172S, p.Gly172Ser
- **Genomic HGVS (GRCh38 / GRCh37 / RefSeqGene):** NC_000001.10:g.94568627C>T, NC_000001.11:g.94103071C>T
- **dbSNP rsID(s):** rs61748532
- **ClinVar Variation ID(s):** 99347

### Extraction Rules
1. Match any mention of the variant using ANY of the gene and variant aliases above (including legacy protein/cDNA numbering or spacing variations).
2. Ignore findings that apply only to other variants in ABCA4 unless they are reported in *cis*/*trans* (compound heterozygous) with the target variant.
3. For each extracted claim, quote the exact alias used in the paper.
"""

file_path = './test_data/ABCA4/c.514G_A/Passerini_2010_1926586735.pdf'
prompt = './prompts/1_pass/new_COT_few_shot.txt'
model = "gpt-oss:120b"

# Start port forward
port_command = [
    "ssh",
    "-f",  
    "-N",
    "-L", "11439:172.17.0.1:11434",
    "amelanidelahoz@ollama.res.oicr.on.ca"
]

try:
    subprocess.run(port_command, check=True)
    print("SSH tunnel established on localhost:11439")
except subprocess.CalledProcessError as e:
    print(f"Failed to establish SSH tunnel. Exit code: {e.returncode}")

structure_txt_to_json(Path(file_path), prompt, json_file_path, variant_txt, model)

end_time = time.perf_counter()

elapsed_time_sec = end_time - start_time
elapsed_hours = elapsed_time_sec // 3600
remaining_secs = elapsed_time_sec % 3600
elapsed_mins = remaining_secs // 60
elapsed_sec = remaining_secs % 60
print("-"*80)
print(f"Total elapsed time: {elapsed_time_sec:.6f} seconds")
print(f"Elapsed time formatted: {elapsed_hours:.0f}h {elapsed_mins:.0f}m {elapsed_sec:.0f}s")

# Kill port forward
# Safely get the current username in Python instead of relying on shell expansion ($USER)
current_user = os.environ.get("USER")

command = [
    "pkill",
    "-u", current_user,
    "-f", "ssh -f -N -L 11439"
]

result = subprocess.run(command)

# pkill exit codes:
# 0 = One or more processes matched and were killed
# 1 = No matching processes were found
if result.returncode == 0:
    print("SSH tunnel closed.")
elif result.returncode == 1:
    print("No active SSH tunnel found to close.")
else:
    print(f"pkill encountered an error (exit code: {result.returncode})")
