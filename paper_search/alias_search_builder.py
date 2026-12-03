import re
import requests
from dataclasses import dataclass, field
from typing import Dict, List, Set

import hgvs.parser
import hgvs.dataproviders.uta
import hgvs.assemblymapper
import hgvs.validator
from hgvs.exceptions import HGVSError


CLINVAR_API_URL = "https://clinicaltables.nlm.nih.gov/api/variants/v4/search"


@dataclass
class VariantAliases:
    gene_symbol: str
    input_hgvs_c: str
    gene_aliases: Set[str] = field(default_factory=set)
    coding_hgvs: Set[str] = field(default_factory=set)      # e.g., NM_000350.3:c.514G>A
    coding_short: Set[str] = field(default_factory=set)     # e.g., c.514G>A, 514G>A
    protein_hgvs: Set[str] = field(default_factory=set)     # e.g., NP_000341.2:p.Gly172Ser
    protein_short: Set[str] = field(default_factory=set)    # e.g., p.Gly172Ser, Gly172Ser, G172S
    genomic_hgvs: Set[str] = field(default_factory=set)     # e.g., NC_000001.11:g.94111535C>T
    rsids: Set[str] = field(default_factory=set)            # e.g., rs61751383
    clinvar_ids: Set[str] = field(default_factory=set)      # e.g., 99346


def normalize_hgvs_c(hgvs_c: str) -> str:
    """
    Sanitizes common non-standard coding HGVS inputs (e.g., 'c.514G_A' -> 'c.514G>A',
    or missing 'c.' prefix) while leaving true ranges like 'c.514_516del' intact.
    """
    s = hgvs_c.strip()
    if not s.startswith("c."):
        s = f"c.{s}"
    # Replace underscore between two single nucleotides at the end (e.g., 514G_A -> 514G>A)
    s = re.sub(r"([ACGTacgt])_([ACGTacgt])$", lambda m: f"{m.group(1).upper()}>{m.group(2).upper()}", s)
    return s


def expand_coding_literature_forms(c_str: str) -> Set[str]:
    """Generates common shorthand notations used in PubMed abstracts for a c. string."""
    short = c_str.split(":", 1)[-1]
    forms = {short}
    if short.startswith("c."):
        no_prefix = short[2:]
        forms.add(no_prefix)
        if ">" in no_prefix:
            forms.add(no_prefix.replace(">", "->"))
    return forms


def expand_protein_literature_forms(p_str: str) -> Set[str]:
    """Generates common shorthand notations used in papers for a p. string."""
    short = p_str.split(":", 1)[-1]
    clean = re.sub(r"[()]", "", short)  # Remove HGVS uncertainty parentheses: p.(Gly172Ser) -> p.Gly172Ser
    forms = {clean}
    if clean.startswith("p."):
        no_prefix = clean[2:]
        forms.add(no_prefix)
        # Older literature often uses 'X' or '*' for stop codons (Ter)
        if "Ter" in no_prefix:
            forms.add(no_prefix.replace("Ter", "*"))
            forms.add(no_prefix.replace("Ter", "X"))
            forms.add(f"p.{no_prefix.replace('Ter', '*')}")
        elif "*" in no_prefix:
            forms.add(no_prefix.replace("*", "X"))
    return forms


def fetch_from_biocommons_hgvs(gene_symbol: str, hgvs_c: str, result: VariantAliases) -> None:
    """
    Uses biocommons/hgvs + UTA to retrieve gene aliases, validate transcripts,
    and project c. -> g. (GRCh38 & GRCh37) and c. -> p. (3-letter & 1-letter).
    """
    hp = hgvs.parser.Parser()
    hdp = hgvs.dataproviders.uta.connect()
    ev = hgvs.validator.ExtrinsicValidator(hdp)
    am38 = hgvs.assemblymapper.AssemblyMapper(hdp, assembly_name="GRCh38", alt_aln_method="splign")
    am37 = hgvs.assemblymapper.AssemblyMapper(hdp, assembly_name="GRCh37", alt_aln_method="splign")

    # 1. Fetch official gene aliases from UTA
    gene_info = hdp.get_gene_info(gene_symbol)
    if gene_info and gene_info.get("aliases"):
        for alias in gene_info["aliases"].split(","):
            alias = alias.strip()
            if alias:
                result.gene_aliases.add(alias)

    # 2. Retrieve RefSeq coding transcripts (NM_) for the gene
    tx_rows = hdp.get_tx_for_gene(gene_symbol)
    nm_transcripts = sorted(
        {row["tx_ac"] for row in tx_rows if row["tx_ac"].startswith("NM_")},
        reverse=True,
    )

    # 3. Validate and project across matching transcripts
    for tx in nm_transcripts:
        try:
            var_c = hp.parse_hgvs_variant(f"{tx}:{hgvs_c}")
            # Ensure reference base matches the transcript sequence
            if not ev.validate(var_c):
                continue

            result.coding_hgvs.add(str(var_c))
            result.coding_short.update(expand_coding_literature_forms(str(var_c)))

            # Project to GRCh38 and GRCh37 genomic coordinates
            for mapper in (am38, am37):
                try:
                    var_g = mapper.c_to_g(var_c)
                    result.genomic_hgvs.add(str(var_g))
                except HGVSError:
                    pass

            # Project to protein (both 3-letter and 1-letter amino acid codes)
            try:
                var_p = am38.c_to_p(var_c)
                p_3letter = var_p.format(conf={"p_3_letter": True, "p_term_asterisk": False})
                p_1letter = var_p.format(conf={"p_3_letter": False, "p_term_asterisk": True})

                result.protein_hgvs.add(p_3letter)
                result.protein_hgvs.add(p_1letter)
                result.protein_short.update(expand_protein_literature_forms(p_3letter))
                result.protein_short.update(expand_protein_literature_forms(p_1letter))
            except HGVSError:
                pass

        except HGVSError:
            continue


def fetch_from_clinvar_api(gene_symbol: str, hgvs_c: str, result: VariantAliases) -> None:
    """
    Queries NCBI Clinical Tables / ClinVar v4 API for curated HGVS expressions,
    dbSNP rsIDs, and ClinVar Variation IDs.
    """
    params = {
        "terms": f"{gene_symbol} {hgvs_c}",
        "ef": "VariationID,GeneSymbol,HGVS_c,HGVS_p,HGVS_exprs,AminoAcidChange,NucleotideChange,dbSNP",
        "maxList": 10,
    }
    resp = requests.get(CLINVAR_API_URL, params=params, timeout=15)
    resp.raise_for_status()
    data = resp.json()

    # Clinical Tables response format: [total_count, codes, extra_fields_dict, display_strings]
    if not data or data[0] == 0:
        return

    extra = data[2]
    count = len(data[1])

    for i in range(count):
        row_gene = (extra.get("GeneSymbol") or [""] * count)[i]
        row_nuc = (extra.get("NucleotideChange") or [""] * count)[i]
        row_exprs = (extra.get("HGVS_exprs") or [[]] * count)[i] or []

        # Verify exact gene and coding variant match to filter out fuzzy hits
        if row_gene.upper() != gene_symbol.upper():
            continue
        if hgvs_c not in (row_nuc or "") and not any(hgvs_c in expr for expr in row_exprs):
            continue

        var_id = (extra.get("VariationID") or [""] * count)[i]
        if var_id:
            result.clinvar_ids.add(str(var_id))

        rsid = (extra.get("dbSNP") or [""] * count)[i]
        if rsid:
            result.rsids.add(rsid if rsid.startswith("rs") else f"rs{rsid}")

        aa_change = (extra.get("AminoAcidChange") or [""] * count)[i]
        if aa_change:
            result.protein_short.update(expand_protein_literature_forms(aa_change))

        for expr in row_exprs:
            if ":c." in expr:
                result.coding_hgvs.add(expr)
                result.coding_short.update(expand_coding_literature_forms(expr))
            elif ":p." in expr:
                result.protein_hgvs.add(expr)
                result.protein_short.update(expand_protein_literature_forms(expr))
            elif ":g." in expr:
                result.genomic_hgvs.add(expr)


def build_pubmed_query(
    aliases: VariantAliases,
    field_tag: str = "[Title/Abstract]",
    min_gene_alias_len: int = 3,
) -> str:
    """
    Constructs a PubMed boolean search string:
      ((Gene OR GeneAliases) AND (CodingForms OR ProteinForms)) OR (rsIDs)

    rsIDs are placed in a top-level OR clause because they are globally unique
    and papers occasionally cite an rsID without repeating the gene symbol in the abstract.
    """
    gene_terms = sorted(
        {aliases.gene_symbol}
        | {a for a in aliases.gene_aliases if len(a) >= min_gene_alias_len}
    )
    variant_terms = sorted(aliases.coding_short | aliases.protein_short)

    gene_block = " OR ".join(f'"{term}"{field_tag}' for term in gene_terms)
    variant_block = " OR ".join(f'"{term}"{field_tag}' for term in variant_terms)

    core_query = f"({gene_block}) AND ({variant_block})"

    if aliases.rsids:
        rsid_block = " OR ".join(f'"{rs}"[All Fields]' for rs in sorted(aliases.rsids))
        return f"({core_query}) OR ({rsid_block})"

    return core_query


def build_llm_extraction_prompt(aliases: VariantAliases) -> str:
    """
    Constructs a structured alias reference block to embed in an LLM extraction prompt.
    """
    return f"""
Extract all clinical, functional, and phenotypic evidence from the provided paper that refers specifically to the target variant below.

### Target Variant Identity & Known Aliases
- **Primary Gene Symbol:** {aliases.gene_symbol}
- **Gene Aliases:** {', '.join(sorted(aliases.gene_aliases)) or 'None'}
- **Coding HGVS (Full):** {', '.join(sorted(aliases.coding_hgvs)) or 'None'}
- **Coding Shorthand:** {', '.join(sorted(aliases.coding_short)) or 'None'}
- **Protein HGVS (Full):** {', '.join(sorted(aliases.protein_hgvs)) or 'None'}
- **Protein Shorthand (3-letter & 1-letter):** {', '.join(sorted(aliases.protein_short)) or 'None'}
- **Genomic HGVS (GRCh38 / GRCh37 / RefSeqGene):** {', '.join(sorted(aliases.genomic_hgvs)) or 'None'}
- **dbSNP rsID(s):** {', '.join(sorted(aliases.rsids)) or 'None'}
- **ClinVar Variation ID(s):** {', '.join(sorted(aliases.clinvar_ids)) or 'None'}

### Extraction Rules
1. Match any mention of the variant using ANY of the gene and variant aliases above (including legacy protein/cDNA numbering or spacing variations).
2. Ignore findings that apply only to other variants in {aliases.gene_symbol} unless they are reported in *cis*/*trans* (compound heterozygous) with the target variant.
3. For each extracted claim, quote the exact alias used in the paper."""


def generate_variant_search_assets(gene_symbol: str, raw_hgvs_c: str) -> Dict[str, object]:
    """Main entry point: collects aliases and returns both PubMed query and LLM prompt."""
    clean_c = normalize_hgvs_c(raw_hgvs_c)
    aliases = VariantAliases(gene_symbol=gene_symbol.upper(), input_hgvs_c=clean_c)
    aliases.coding_short.update(expand_coding_literature_forms(clean_c))

    fetch_from_biocommons_hgvs(aliases.gene_symbol, clean_c, aliases)
    fetch_from_clinvar_api(aliases.gene_symbol, clean_c, aliases)

    return {
        "aliases": aliases,
        "pubmed_query": build_pubmed_query(aliases),
        "llm_prompt": build_llm_extraction_prompt(aliases),
    }


output = generate_variant_search_assets("ABCA4", "c.514G_A")

print("=== PUBMED SEARCH STRING ===")
print(output["pubmed_query"])
print("\n=== LLM EXTRACTION PROMPT ===")
print(output["llm_prompt"])