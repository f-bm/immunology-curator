#!/usr/bin/env python3
"""
Module PubMed (NCBI E-utilities) & Audit Bibliométrique (Clarivate JCR JIF > 4).
- Interroge PubMed en direct (esearch + efetch XML)
- Filtre strictement les revues à Facteur d'Impact Clarivate JCR > 4
- Fournit un corpus vérifié (PMID, auteurs, titre, revue, année, JIF, résumé)
- Vérifie en post-traitement chaque PMID cité dans la fiche finale
"""

import json
import os
import re
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from typing import Dict, List, Optional, Tuple

NCBI_BASE = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"


def _ssl_context():
    cafile = os.environ.get("SSL_CERT_FILE") or os.environ.get("CURL_CA_BUNDLE")
    if cafile and os.path.exists(cafile):
        return ssl.create_default_context(cafile=cafile)
    return ssl.create_default_context()

# Table de référence Clarivate JCR (millésime 2024/2025) — Revues biomédicales majeures avec JIF > 4.0
# Clés normalisées (minuscules, sans ponctuation superflue) couvrant noms complets ET abréviations MedlineTA
JIF_TABLE: Dict[str, Tuple[str, float]] = {
    # Médecine générale & Sciences multidisciplinaires
    "lancet": ("The Lancet", 98.4),
    "the lancet": ("The Lancet", 98.4),
    "n engl j med": ("New England Journal of Medicine", 96.2),
    "new england journal of medicine": ("New England Journal of Medicine", 96.2),
    "bmj": ("BMJ", 93.6),
    "jama": ("JAMA", 63.1),
    "nat med": ("Nature Medicine", 58.7),
    "nature medicine": ("Nature Medicine", 58.7),
    "nature": ("Nature", 50.5),
    "cell": ("Cell", 45.5),
    "science": ("Science", 44.7),
    "nat rev drug discov": ("Nature Reviews Drug Discovery", 122.7),
    "nature reviews drug discovery": ("Nature Reviews Drug Discovery", 122.7),
    "nat rev dis primers": ("Nature Reviews Disease Primers", 76.9),
    "nature reviews disease primers": ("Nature Reviews Disease Primers", 76.9),
    "nat rev clin oncol": ("Nature Reviews Clinical Oncology", 81.1),
    "ann intern med": ("Annals of Internal Medicine", 19.6),
    "annals of internal medicine": ("Annals of Internal Medicine", 19.6),
    "jama intern med": ("JAMA Internal Medicine", 22.5),
    "nat biotechnol": ("Nature Biotechnology", 33.1),
    "nature biotechnology": ("Nature Biotechnology", 33.1),
    "nat genet": ("Nature Genetics", 31.7),
    "nature genetics": ("Nature Genetics", 31.7),
    "cell stem cell": ("Cell Stem Cell", 19.8),
    "sci transl med": ("Science Translational Medicine", 15.8),
    "science translational medicine": ("Science Translational Medicine", 15.8),
    "nat commun": ("Nature Communications", 14.7),
    "nature communications": ("Nature Communications", 14.7),
    "sci adv": ("Science Advances", 11.7),
    "science advances": ("Science Advances", 11.7),
    "proc natl acad sci u s a": ("PNAS", 9.4),
    "pnas": ("PNAS", 9.4),
    "j clin invest": ("Journal of Clinical Investigation", 13.3),
    "journal of clinical investigation": ("Journal of Clinical Investigation", 13.3),
    "jci insight": ("JCI Insight", 6.3),
    "j exp med": ("Journal of Experimental Medicine", 12.6),
    "journal of experimental medicine": ("Journal of Experimental Medicine", 12.6),
    "signal transduct target ther": ("Signal Transduction and Targeted Therapy", 40.8),
    "mol ther": ("Molecular Therapy", 12.1),
    "molecular therapy": ("Molecular Therapy", 12.1),
    "ebiomedicine": ("eBioMedicine", 9.7),
    "eclinicalmedicine": ("eClinicalMedicine", 9.6),
    "plos med": ("PLOS Medicine", 10.5),
    "bmc med": ("BMC Medicine", 7.0),
    "j intern med": ("Journal of Internal Medicine", 9.0),
    "am j med": ("American Journal of Medicine", 5.1),
    "mayo clin proc": ("Mayo Clinic Proceedings", 6.9),
    "can med assoc j": ("CMAJ", 9.4),
    "cmaj": ("CMAJ", 9.4),
    "elife": ("eLife", 6.4),
    "cell rep": ("Cell Reports", 7.5),
    "cell rep med": ("Cell Reports Medicine", 11.7),
    "embo mol med": ("EMBO Molecular Medicine", 9.0),
    "j clin med": ("Journal of Clinical Medicine", 3.0),  # <= 4, explicitement filtré

    # Immunologie & Allergologie
    "nat rev immunol": ("Nature Reviews Immunology", 67.7),
    "nature reviews immunology": ("Nature Reviews Immunology", 67.7),
    "nat immunol": ("Nature Immunology", 27.7),
    "nature immunology": ("Nature Immunology", 27.7),
    "immunity": ("Immunity", 25.5),
    "annu rev immunol": ("Annual Review of Immunology", 29.7),
    "sci immunol": ("Science Immunology", 17.6),
    "science immunology": ("Science Immunology", 17.6),
    "cell mol immunol": ("Cellular & Molecular Immunology", 21.8),
    "trends immunol": ("Trends in Immunology", 13.1),
    "allergy": ("Allergy", 12.6),
    "j allergy clin immunol": ("Journal of Allergy and Clinical Immunology", 11.4),
    "journal of allergy and clinical immunology": ("Journal of Allergy and Clinical Immunology", 11.4),
    "immunol rev": ("Immunological Reviews", 8.3),
    "autoimmun rev": ("Autoimmunity Reviews", 9.2),
    "autoimmunity reviews": ("Autoimmunity Reviews", 9.2),
    "j allergy clin immunol pract": ("JACI: In Practice", 8.2),
    "j autoimmun": ("Journal of Autoimmunity", 7.9),
    "journal of autoimmunity": ("Journal of Autoimmunity", 7.9),
    "front immunol": ("Frontiers in Immunology", 5.7),
    "frontiers in immunology": ("Frontiers in Immunology", 5.7),
    "clin rev allergy immunol": ("Clinical Reviews in Allergy & Immunology", 8.4),
    "j clin immunol": ("Journal of Clinical Immunology", 7.2),
    "journal of clinical immunology": ("Journal of Clinical Immunology", 7.2),
    "clin immunol": ("Clinical Immunology", 4.5),
    "eur j immunol": ("European Journal of Immunology", 4.5),
    "mucosal immunol": ("Mucosal Immunology", 7.9),
    "j immunol": ("Journal of Immunology", 3.6),  # <= 4
    "j hum immun": ("Journal of Human Immunity", 5.0),

    # Rhumatologie & Maladies systémiques
    "nat rev rheumatol": ("Nature Reviews Rheumatology", 29.4),
    "nature reviews rheumatology": ("Nature Reviews Rheumatology", 29.4),
    "lancet rheumatol": ("The Lancet Rheumatology", 15.0),
    "the lancet rheumatology": ("The Lancet Rheumatology", 15.0),
    "ann rheum dis": ("Annals of the Rheumatic Diseases", 20.3),
    "annals of the rheumatic diseases": ("Annals of the Rheumatic Diseases", 20.3),
    "arthritis rheumatol": ("Arthritis & Rheumatology", 11.4),
    "arthritis & rheumatology": ("Arthritis & Rheumatology", 11.4),
    "rheumatology (oxford)": ("Rheumatology (Oxford)", 4.7),
    "rheumatology": ("Rheumatology (Oxford)", 4.7),
    "rmd open": ("RMD Open", 5.1),
    "arthritis res ther": ("Arthritis Research & Therapy", 4.4),
    "semin arthritis rheum": ("Seminars in Arthritis and Rheumatism", 4.6),
    "arthritis care res (hoboken)": ("Arthritis Care & Research", 3.7),  # <= 4
    "j rheumatol": ("Journal of Rheumatology", 3.6),  # <= 4
    "joint bone spine": ("Joint Bone Spine", 3.8),  # <= 4
    "ther adv musculoskelet dis": ("Therapeutic Advances in Musculoskeletal Disease", 4.2),
    "curr opin rheumatol": ("Current Opinion in Rheumatology", 4.2),
    "lupus sci med": ("Lupus Science & Medicine", 3.7),  # <= 4
    "pediatr rheumatol online j": ("Pediatric Rheumatology", 2.8),  # <= 4

    # Hématologie & Greffe
    "lancet haematol": ("The Lancet Haematology", 15.4),
    "blood": ("Blood", 21.0),
    "blood rev": ("Blood Reviews", 6.9),
    "blood adv": ("Blood Advances", 7.4),
    "blood advances": ("Blood Advances", 7.4),
    "haematologica": ("Haematologica", 8.2),
    "leukemia": ("Leukemia", 12.8),
    "am j hematol": ("American Journal of Hematology", 10.1),
    "br j haematol": ("British Journal of Haematology", 5.1),
    "j hematol oncol": ("Journal of Hematology & Oncology", 29.5),
    "bone marrow transplant": ("Bone Marrow Transplantation", 4.5),
    "transplant cell ther": ("Transplantation and Cellular Therapy", 3.2),  # <= 4

    # Gastro-entérologie (MICI)
    "lancet gastroenterol hepatol": ("The Lancet Gastroenterology & Hepatology", 30.9),
    "gastroenterology": ("Gastroenterology", 25.7),
    "gut": ("Gut", 23.0),
    "nat rev gastroenterol hepatol": ("Nature Reviews Gastroenterology & Hepatology", 45.9),
    "clin gastroenterol hepatol": ("Clinical Gastroenterology and Hepatology", 11.6),
    "j crohns colitis": ("Journal of Crohn's and Colitis", 8.3),
    "am j gastroenterol": ("American Journal of Gastroenterology", 8.0),
    "aliment pharmacol ther": ("Alimentary Pharmacology & Therapeutics", 6.6),
    "inflamm bowel dis": ("Inflammatory Bowel Diseases", 4.5),

    # Dermatologie
    "jama dermatol": ("JAMA Dermatology", 11.5),
    "j am acad dermatol": ("Journal of the American Academy of Dermatology", 12.8),
    "br j dermatol": ("British Journal of Dermatology", 11.0),
    "j eur acad dermatol venereol": ("JEADV", 8.4),
    "j invest dermatol": ("Journal of Investigative Dermatology", 5.7),
    "am j clin dermatol": ("American Journal of Clinical Dermatology", 8.6),
    "allergy asthma immunol res": ("Allergy, Asthma & Immunology Research", 4.1),

    # Néphrologie, Pneumologie, Neurologie, Pédiatrie, Infectiologie
    "lancet respir med": ("The Lancet Respiratory Medicine", 38.7),
    "am j respir crit care med": ("AJRCCM", 19.3),
    "eur respir j": ("European Respiratory Journal", 16.6),
    "chest": ("Chest", 9.5),
    "thorax": ("Thorax", 9.0),
    "kidney int": ("Kidney International", 14.8),
    "j am soc nephrol": ("JASN", 10.3),
    "clin j am soc nephrol": ("CJASN", 8.5),
    "nat rev nephrol": ("Nature Reviews Nephrology", 28.6),
    "lancet neurol": ("The Lancet Neurology", 46.5),
    "jama neurol": ("JAMA Neurology", 20.4),
    "brain": ("Brain", 10.6),
    "ann neurol": ("Annals of Neurology", 8.1),
    "neurology": ("Neurology", 8.4),
    "lancet child adolesc health": ("The Lancet Child & Adolescent Health", 19.9),
    "jama pediatr": ("JAMA Pediatrics", 24.7),
    "pediatrics": ("Pediatrics", 6.2),
    "j pediatr": ("Journal of Pediatrics", 3.9),  # <= 4
    "arch dis child": ("Archives of Disease in Childhood", 4.3),
    "lancet infect dis": ("The Lancet Infectious Diseases", 36.4),
    "clin infect dis": ("Clinical Infectious Diseases", 8.2),
    "clin microbiol infect": ("Clinical Microbiology and Infection", 10.9),
    "j infect": ("Journal of Infection", 14.3),

    # Pharmacologie, Économie de la santé, Obstétrique
    "drugs": ("Drugs", 13.0),
    "biodrugs": ("BioDrugs", 5.4),
    "pharmacol rev": ("Pharmacological Reviews", 19.3),
    "clin pharmacol ther": ("Clinical Pharmacology & Therapeutics", 6.3),
    "pharmacoeconomics": ("PharmacoEconomics", 4.4),
    "value health": ("Value in Health", 4.9),
    "mabs": ("mAbs", 5.6),
    "am j obstet gynecol": ("American Journal of Obstetrics and Gynecology", 8.7),
    "obstet gynecol": ("Obstetrics & Gynecology", 5.7),
    "hum reprod update": ("Human Reproduction Update", 14.8),
    "cochrane database syst rev": ("Cochrane Database of Systematic Reviews", 8.8),
    "diabetes care": ("Diabetes Care", 14.8),
    "eur heart j": ("European Heart Journal", 37.6),
    "circulation": ("Circulation", 35.5),
    "j am coll cardiol": ("JACC", 21.7),
    "ophthalmology": ("Ophthalmology", 13.1),
    "jama ophthalmol": ("JAMA Ophthalmology", 7.8),
}


def normalize_journal(name: str) -> str:
    s = (name or "").strip().lower()
    s = s.replace("&amp;", "&").replace(".", "")
    s = re.sub(r"\s+", " ", s)
    return s


def lookup_jif(journal_name: str, medline_ta: str = "") -> Optional[Tuple[str, float]]:
    for cand in (medline_ta, journal_name):
        key = normalize_journal(cand)
        if not key:
            continue
        if key in JIF_TABLE:
            canon, jif = JIF_TABLE[key]
            return (canon, jif) if jif > 4.0 else None
        # Retrait d'éventuel suffixe entre parenthèses ex "lancet (london, england)"
        stripped = re.sub(r"\s*\([^)]*\)$", "", key).strip()
        if stripped in JIF_TABLE:
            canon, jif = JIF_TABLE[stripped]
            return (canon, jif) if jif > 4.0 else None
    return None


def _ncbi_get(endpoint: str, params: Dict[str, str], timeout: int = 30) -> bytes:
    params = dict(params)
    params.setdefault("tool", "diu-immuno-researcher")
    params.setdefault("email", "fred.immuno@local")
    url = f"{NCBI_BASE}/{endpoint}?{urllib.parse.urlencode(params)}"
    for attempt in range(3):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "DIU-Immuno-Bot/1.0"})
            with urllib.request.urlopen(req, timeout=timeout, context=_ssl_context()) as resp:
                return resp.read()
        except Exception:
            if attempt == 2:
                raise
            time.sleep(1.5 * (attempt + 1))
    return b""


def search_pmids(query: str, retmax: int = 25) -> List[str]:
    raw = _ncbi_get(
        "esearch.fcgi",
        {
            "db": "pubmed",
            "term": query,
            "retmax": str(retmax),
            "sort": "relevance",
            "retmode": "json",
        },
    )
    data = json.loads(raw.decode("utf-8"))
    return data.get("esearchresult", {}).get("idlist", [])


def fetch_pubmed_articles(pmids: List[str]) -> List[dict]:
    if not pmids:
        return []
    articles = []
    # Lots de 30 max
    for i in range(0, len(pmids), 30):
        batch = pmids[i : i + 30]
        raw = _ncbi_get(
            "efetch.fcgi",
            {"db": "pubmed", "id": ",".join(batch), "retmode": "xml"},
            timeout=45,
        )
        root = ET.fromstring(raw)
        for art in root.findall(".//PubmedArticle"):
            pmid = (art.findtext(".//MedlineCitation/PMID") or "").strip()
            title_el = art.find(".//Article/ArticleTitle")
            title = "".join(title_el.itertext()).strip() if title_el is not None else ""
            journal = (art.findtext(".//Article/Journal/Title") or "").strip()
            medline_ta = (art.findtext(".//MedlineCitation/MedlineJournalInfo/MedlineTA") or "").strip()
            year = (
                art.findtext(".//Article/Journal/JournalIssue/PubDate/Year")
                or art.findtext(".//Article/Journal/JournalIssue/PubDate/MedlineDate")
                or ""
            )[:4]
            # Premier auteur
            authors = []
            for au in art.findall(".//Article/AuthorList/Author")[:3]:
                last = au.findtext("LastName") or au.findtext("CollectiveName") or ""
                init = au.findtext("Initials") or ""
                if last:
                    authors.append(f"{last} {init}".strip())
            author_str = ", ".join(authors) + (" et al." if len(art.findall(".//Article/AuthorList/Author")) > 3 else "")
            # Résumé
            abs_parts = []
            for ab in art.findall(".//Article/Abstract/AbstractText"):
                label = ab.attrib.get("Label", "")
                txt = "".join(ab.itertext()).strip()
                if txt:
                    abs_parts.append(f"{label}: {txt}" if label else txt)
            abstract = " ".join(abs_parts)[:1500]
            # DOI / PMCID
            doi = ""
            pmcid = ""
            for aid in art.findall(".//PubmedData/ArticleIdList/ArticleId"):
                if aid.attrib.get("IdType") == "doi":
                    doi = (aid.text or "").strip()
                elif aid.attrib.get("IdType") == "pmc":
                    pmcid = (aid.text or "").strip()

            jif_hit = lookup_jif(journal, medline_ta)
            articles.append({
                "pmid": pmid,
                "pmcid": pmcid,
                "doi": doi,
                "title": title,
                "authors": author_str or "Collectif",
                "journal": jif_hit[0] if jif_hit else (journal or medline_ta),
                "medline_ta": medline_ta,
                "year": year,
                "jif": jif_hit[1] if jif_hit else None,
                "abstract": abstract,
                "url": f"https://pubmed.ncbi.nlm.nih.gov/{pmid}/",
            })
        time.sleep(0.4)
    return articles


def _broaden_query(q: str) -> str:
    """Élargit automatiquement une requête PubMed trop restrictive (trop de termes en AND implicite)."""
    dp_m = re.search(r"\d{4}:\d{4}\[dp\]", q)
    dp = dp_m.group(0) if dp_m else "2020:2026[dp]"
    clean = re.sub(r"\d{4}:\d{4}\[dp\]|review\[pt\]|\[au\]", " ", q, flags=re.IGNORECASE)
    clean = re.sub(r"[()\"']", " ", clean)
    stop = {"and", "or", "not", "the", "of", "in", "for", "with", "on", "to", "a", "an", "clinical", "trials"}
    tokens = [t for t in clean.split() if len(t) > 2 and t.lower() not in stop]
    if len(tokens) <= 4:
        return f"{' '.join(tokens)} {dp}"
    # Garder les 2 premiers concepts + OR sur les suivants (max 6)
    head = " ".join(tokens[:2])
    tail = " OR ".join(tokens[2:8])
    return f"({head}) AND ({tail}) AND {dp}"


def retrieve_jif_filtered_corpus(queries: List[str], max_articles: int = 30) -> Tuple[List[dict], List[str]]:
    """
    Exécute les requêtes PubMed, récupère les métadonnées/résumés,
    filtre STRICTEMENT sur JIF > 4.0, dédoublonne et trie par JIF décroissant + récence.
    Élargit automatiquement toute requête retournant < 5 résultats.
    Retourne (articles_retenus, revues_exclues_echantillon).
    """
    seen_pmids = []
    seen_set = set()
    for q in queries:
        try:
            ids = search_pmids(q, retmax=25)
            if len(ids) < 5:
                broad_q = _broaden_query(q)
                if broad_q != q:
                    time.sleep(0.35)
                    extra_ids = search_pmids(broad_q, retmax=25)
                    ids = list(dict.fromkeys(ids + extra_ids))
            for pid in ids:
                if pid not in seen_set:
                    seen_set.add(pid)
                    seen_pmids.append(pid)
            time.sleep(0.35)
        except Exception as e:
            print(f"⚠️ Erreur esearch PubMed ({q[:60]}...): {e}")

    all_articles = fetch_pubmed_articles(seen_pmids[:90])
    kept = []
    excluded_journals = set()
    for a in all_articles:
        if a["jif"] is not None and a["jif"] > 4.0 and a["pmid"]:
            kept.append(a)
        else:
            if a["journal"]:
                excluded_journals.add(a["journal"])

    # Trier par récence pondérée + JIF
    def sort_key(x):
        yr = int(x["year"]) if x["year"].isdigit() else 2000
        recency_bonus = 15 if yr >= 2023 else (8 if yr >= 2020 else 0)
        return (recency_bonus + min(x["jif"], 60.0), yr)

    kept.sort(key=sort_key, reverse=True)
    return kept[:max_articles], sorted(excluded_journals)[:12]


def format_corpus_for_prompt(articles: List[dict]) -> str:
    lines = ["=== CORPUS PUBMED VÉRIFIÉ (STRICTEMENT JIF CLARIVATE > 4.0) ==="]
    for idx, a in enumerate(articles, 1):
        lines.append(
            f"[{idx}] PMID: {a['pmid']} | {a['authors']} ({a['year']}) | "
            f"{a['journal']} (JIF: {a['jif']}) | {a['title']}\n"
            f"    URL: {a['url']}\n"
            f"    Résumé: {a['abstract'][:700]}"
        )
    return "\n\n".join(lines)


def verify_pmids_live(pmids: List[str]) -> Dict[str, dict]:
    """Vérifie en direct une liste de PMIDs contre PubMed."""
    clean = sorted({p.strip() for p in pmids if p.strip().isdigit()})
    if not clean:
        return {}
    arts = fetch_pubmed_articles(clean)
    return {a["pmid"]: a for a in arts if a["pmid"]}
