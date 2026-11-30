#!/usr/bin/env python3
"""
Ajoute l'intégralité de l'abstract original (récupéré depuis PubMed via PMID)
aux articles déjà présents dans '📰 Journal des Veilles Immunologie' et dans
leurs fiches miroirs de '🧬 Maladies IUIS 2024' (sans créer de doublons).
"""

import os
import re
import sys
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

from dotenv import load_dotenv

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(PROJECT_DIR)
load_dotenv(os.path.join(PROJECT_DIR, ".env"))
sys.path.insert(0, os.path.join(PROJECT_DIR, "src"))

from notion import NotionImmunoManager, build_abstract_blocks, call_with_retry


def fetch_abstracts_by_pmids(pmids: list) -> dict:
    if not pmids:
        return {}
    url = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi?" + urllib.parse.urlencode({
        "db": "pubmed",
        "id": ",".join(pmids),
        "retmode": "xml",
    })
    req = urllib.request.Request(url, headers={"User-Agent": "ImmunologyCurator/1.0"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        root = ET.fromstring(resp.read())

    out = {}
    for article_node in root.findall(".//PubmedArticle"):
        pmid = (article_node.findtext(".//MedlineCitation/PMID", default="") or "").strip()
        abstract_parts = []
        for node in article_node.findall(".//AbstractText"):
            label = node.get("Label")
            text = "".join(node.itertext()).strip()
            if label and text:
                abstract_parts.append(f"{label}: {text}")
            elif text:
                abstract_parts.append(text)
        if pmid and abstract_parts:
            out[pmid] = "\n\n".join(abstract_parts).strip()
    return out


def page_already_has_abstract(client, page_id: str) -> bool:
    res = call_with_retry(client.blocks.children.list, block_id=page_id, page_size=100)
    for b in res.get("results", []):
        if b.get("type") == "heading_3":
            txt = "".join(t.get("plain_text", "") for t in b.get("heading_3", {}).get("rich_text", []))
            if "abstract" in txt.lower():
                return True
    return False


def main():
    mgr = NotionImmunoManager()
    ds_id = mgr.cfg.get("watch_ds_id")
    if not mgr.client or not ds_id:
        print("❌ Base Journal des Veilles non configurée.")
        sys.exit(1)

    # 1. Lister toutes les lignes du Journal des Veilles
    rows = []
    cursor = None
    while True:
        params = {"data_source_id": ds_id, "page_size": 100}
        if cursor:
            params["start_cursor"] = cursor
        res = call_with_retry(mgr.client.data_sources.query, **params)
        rows.extend(res.get("results", []))
        if not res.get("has_more"):
            break
        cursor = res.get("next_cursor")

    print(f"📋 {len(rows)} articles trouvés dans 'Journal des Veilles Immunologie'.")

    # 2. Extraire tous les PMIDs
    items = []
    pmids = []
    for r in rows:
        props = r.get("properties", {})
        title = "".join(t.get("plain_text", "") for t in props.get("Article", {}).get("title", [])).strip()
        url = (props.get("PubMed", {}).get("url") or "").strip()
        iuis_url = (props.get("Fiche IUIS", {}).get("url") or "").strip()
        m = re.search(r"pubmed\.ncbi\.nlm\.nih\.gov/(\d+)", url)
        pmid = m.group(1) if m else ""
        if pmid:
            pmids.append(pmid)
        iuis_parent_id = iuis_url.rstrip("/").split("/")[-1] if iuis_url else ""
        items.append({
            "watch_page_id": r["id"],
            "title": title,
            "pmid": pmid,
            "iuis_parent_id": iuis_parent_id,
        })

    # 3. Récupérer tous les abstracts originaux en 1 seul appel PubMed
    abstracts = fetch_abstracts_by_pmids(list(set(pmids)))
    print(f"📥 {len(abstracts)}/{len(set(pmids))} abstracts originaux récupérés depuis PubMed.")

    # 4. Ajouter l'abstract à chaque page (Journal des Veilles + fiche miroir IUIS)
    updated_watch = 0
    updated_iuis = 0
    for it in items:
        abs_text = abstracts.get(it["pmid"], "")
        if not abs_text:
            print(f"   ⚠️ Pas d'abstract trouvé pour PMID {it['pmid']} ({it['title'][:50]})")
            continue

        blocks = build_abstract_blocks(abs_text)

        # Page dans Journal des Veilles
        if not page_already_has_abstract(mgr.client, it["watch_page_id"]):
            call_with_retry(mgr.client.blocks.children.append, block_id=it["watch_page_id"], children=blocks)
            updated_watch += 1
            print(f"   ✅ [Journal] Abstract ajouté : {it['title'][:65]}")
        else:
            print(f"   ⏭️ [Journal] Déjà présent : {it['title'][:65]}")

        # Page miroir dans Classification IUIS
        if it["iuis_parent_id"]:
            mirror_id = mgr.find_child_page(it["iuis_parent_id"], it["title"])
            if mirror_id and not page_already_has_abstract(mgr.client, mirror_id):
                call_with_retry(mgr.client.blocks.children.append, block_id=mirror_id, children=blocks)
                updated_iuis += 1
                print(f"   ✅ [IUIS]    Abstract ajouté : {it['title'][:65]}")
        time.sleep(0.2)

    print(f"\n🎉 Terminé ! Abstracts ajoutés : {updated_watch} dans Journal des Veilles, {updated_iuis} dans Classification IUIS.")


if __name__ == "__main__":
    main()
