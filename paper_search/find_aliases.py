import os
import re
import json
from alias_search_builder import VariantAliasBuilder


def find_aliases_for_variants(genes_dir: str, overwrite: bool = False) -> None:
    builder = VariantAliasBuilder(clinvar_delay=0.15)

    try:
        for gene in sorted(os.listdir(genes_dir)):
            current_gene_dir = os.path.join(genes_dir, gene)
            if not os.path.isdir(current_gene_dir):
                continue

            for variant in sorted(os.listdir(current_gene_dir)):
                current_variant_dir = os.path.join(current_gene_dir, variant)
                if not os.path.isdir(current_variant_dir):
                    continue

                # Strip leading gene name plus any separator (_, -, :, space)
                clean_variant = re.sub(
                    rf"^{re.escape(gene)}[\s_:-]*", "", variant, flags=re.IGNORECASE
                ).strip()

                # Keep filename filesystem-safe (avoid '>' or '/' in filenames)
                safe_variant_name = clean_variant.replace(">", "_").replace("/", "_")
                alias_filename = f"{gene}_{safe_variant_name}_alias.json"
                alias_filepath = os.path.join(current_variant_dir, alias_filename)

                if not overwrite and os.path.exists(alias_filepath):
                    print(f"Skipping existing: {gene} {clean_variant}")
                    continue

                print(f"Fetching aliases for {gene} {clean_variant}")
                try:
                    variant_alias_obj = builder.generate_variant_search_assets(gene, clean_variant)
                    variant_alias = {
                        "pubmed_query": variant_alias_obj["pubmed_query"],
                        "llm_prompt": variant_alias_obj["llm_prompt"],
                    }
                    with open(alias_filepath, "w", encoding="utf-8") as file:
                        json.dump(variant_alias, file, indent=2)
                except Exception as exc:
                    print(f"ERROR processing {gene} {clean_variant}: {exc}")
    finally:
        builder.close()


if __name__ == "__main__":
    find_aliases_for_variants("../test_data", True)
    print("ALIAS SEARCH DONE!!!!")