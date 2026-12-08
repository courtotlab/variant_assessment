import os
import re
import time
import warnings
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Dict, List, Set, Tuple

# Silence pkg_resources deprecation warning before importing hgvs
warnings.filterwarnings(
    "ignore",
    message=r"pkg_resources is deprecated as an API.*",
    category=UserWarning,
)
os.environ.setdefault("PGCONNECT_TIMEOUT", "10")

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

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
    coding_hgvs: Set[str] = field(default_factory=set)
    coding_short: Set[str] = field(default_factory=set)
    protein_hgvs: Set[str] = field(default_factory=set)
    protein_short: Set[str] = field(default_factory=set)
    genomic_hgvs: Set[str] = field(default_factory=set)
    rsids: Set[str] = field(default_factory=set)
    clinvar_ids: Set[str] = field(default_factory=set)


def normalize_hgvs_c(hgvs_c: str) -> str:
    s = hgvs_c.strip().lstrip("_-:")
    if not s.startswith("c."):
        s = f"c.{s}"
    s = re.sub(
        r"([ACGTacgt])_([ACGTacgt])$",
        lambda m: f"{m.group(1).upper()}>{m.group(2).upper()}",
        s,
    )
    return s


def expand_coding_literature_forms(c_str: str) -> Set[str]:
    short = c_str.split(":", 1)[-1]
    forms = {short}
    if short.startswith("c."):
        no_prefix = short[2:]
        forms.add(no_prefix)
        if ">" in no_prefix:
            forms.add(no_prefix.replace(">", "->"))
    return forms


def expand_protein_literature_forms(p_str: str) -> Set[str]:
    short = p_str.split(":", 1)[-1]
    clean = re.sub(r"[()]", "", short)
    forms = {clean}
    if clean.startswith("p."):
        no_prefix = clean[2:]
        forms.add(no_prefix)
        if "Ter" in no_prefix:
            forms.add(no_prefix.replace("Ter", "*"))
            forms.add(no_prefix.replace("Ter", "X"))
            forms.add(f"p.{no_prefix.replace('Ter', '*')}")
        elif "*" in no_prefix:
            forms.add(no_prefix.replace("*", "X"))
    return forms


class VariantAliasBuilder:
    """Reusable batch builder: opens UTA and HTTP connections once across all variants."""

    def __init__(self, clinvar_delay: float = 0.15):
        self.clinvar_delay = clinvar_delay
        self.hp = hgvs.parser.Parser()
        self.hdp = hgvs.dataproviders.uta.connect()
        self.ev = hgvs.validator.ExtrinsicValidator(self.hdp)
        self.am38 = hgvs.assemblymapper.AssemblyMapper(
            self.hdp, assembly_name="GRCh38", alt_aln_method="splign"
        )
        self.am37 = hgvs.assemblymapper.AssemblyMapper(
            self.hdp, assembly_name="GRCh37", alt_aln_method="splign"
        )

        # Reusable HTTP session with automatic retry/backoff for rate limits
        self.session = requests.Session()
        retries = Retry(
            total=4,
            backoff_factor=0.5,
            status_forcelist=[429, 500, 502, 503, 504],
        )
        self.session.mount("https://", HTTPAdapter(max_retries=retries))

    @lru_cache(maxsize=None)
    def _get_gene_metadata(self, gene_symbol: str) -> Tuple[Tuple[str, ...], Tuple[str, ...]]:
        """Caches gene aliases and RefSeq NM_ transcripts so each gene is queried only once."""
        aliases: Set[str] = set()
        gene_info = self.hdp.get_gene_info(gene_symbol)
        if gene_info and gene_info.get("aliases"):
            for alias in gene_info["aliases"].split(","):
                alias = alias.strip()
                if alias:
                    aliases.add(alias)

        tx_rows = self.hdp.get_tx_for_gene(gene_symbol)
        nm_transcripts = tuple(
            sorted({row["tx_ac"] for row in tx_rows if row["tx_ac"].startswith("NM_")}, reverse=True)
        )
        return tuple(sorted(aliases)), nm_transcripts

    def _populate_from_hgvs(self, gene_symbol: str, hgvs_c: str, result: VariantAliases) -> None:
        gene_aliases, nm_transcripts = self._get_gene_metadata(gene_symbol)
        result.gene_aliases.update(gene_aliases)

        for tx in nm_transcripts:
            try:
                var_c = self.hp.parse_hgvs_variant(f"{tx}:{hgvs_c}")
                if not self.ev.validate(var_c):
                    continue

                result.coding_hgvs.add(str(var_c))
                result.coding_short.update(expand_coding_literature_forms(str(var_c)))

                for mapper in (self.am38, self.am37):
                    try:
                        result.genomic_hgvs.add(str(mapper.c_to_g(var_c)))
                    except HGVSError:
                        pass

                try:
                    var_p = self.am38.c_to_p(var_c)
                    p_3 = var_p.format(conf={"p_3_letter": True, "p_term_asterisk": False})
                    p_1 = var_p.format(conf={"p_3_letter": False, "p_term_asterisk": True})
                    result.protein_hgvs.update([p_3, p_1])
                    result.protein_short.update(expand_protein_literature_forms(p_3))
                    result.protein_short.update(expand_protein_literature_forms(p_1))
                except HGVSError:
                    pass
            except HGVSError:
                continue

    def _populate_from_clinvar(self, gene_symbol: str, hgvs_c: str, result: VariantAliases) -> None:
        params = {
            "terms": f"{gene_symbol} {hgvs_c}",
            "ef": "VariationID,GeneSymbol,HGVS_c,HGVS_p,HGVS_exprs,AminoAcidChange,NucleotideChange,dbSNP",
            "maxList": 10,
        }
        resp = self.session.get(CLINVAR_API_URL, params=params, timeout=15)
        resp.raise_for_status()
        data = resp.json()

        if not data or data[0] == 0:
            return

        extra = data[2]
        count = len(data[1])
        for i in range(count):
            row_gene = (extra.get("GeneSymbol") or [""] * count)[i]
            row_nuc = (extra.get("NucleotideChange") or [""] * count)[i]
            row_exprs = (extra.get("HGVS_exprs") or [[]] * count)[i] or []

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

        if self.clinvar_delay > 0:
            time.sleep(self.clinvar_delay)

    def generate_variant_search_assets(self, gene_symbol: str, raw_hgvs_c: str) -> Dict[str, object]:
        clean_c = normalize_hgvs_c(raw_hgvs_c)
        gene = gene_symbol.upper()
        aliases = VariantAliases(gene_symbol=gene, input_hgvs_c=clean_c)
        aliases.coding_short.update(expand_coding_literature_forms(clean_c))

        self._populate_from_hgvs(gene, clean_c, aliases)
        self._populate_from_clinvar(gene, clean_c, aliases)

        return {
            "aliases": aliases,
            "pubmed_query": build_pubmed_query(aliases),
            "llm_prompt": build_llm_extraction_prompt(aliases),
        }

    def close(self) -> None:
        self.session.close()


def build_pubmed_query(
    aliases: VariantAliases,
    field_tag: str = "[Title/Abstract]",
    min_gene_alias_len: int = 3,
) -> str:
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
    return f"""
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