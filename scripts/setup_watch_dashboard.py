#!/usr/bin/env python3
"""
Script d'initialisation et de migration du tableau de bord 'Veille immunologie' :
  1. Crée '📦 Archives anciens dossiers' et y déplace les anciens dossiers thématiques sans rien supprimer.
  2. Crée la base de données inline '📰 Journal des Veilles Immunologie' et sauvegarde son ID dans config/iuis_config.json.
  3. Réimporte chronologiquement toutes les semaines archivées (archives/digest_*.json).
  4. Affiche la semaine la plus récente dans l'encadré '🆕 Cette semaine' tout en haut de 'Veille immunologie'.
"""

import glob
import json
import os
import sys

from dotenv import load_dotenv

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(PROJECT_DIR)
load_dotenv(os.path.join(PROJECT_DIR, ".env"))
sys.path.insert(0, os.path.join(PROJECT_DIR, "src"))

from notion import NotionImmunoManager, call_with_retry


def archive_legacy_folders(mgr: NotionImmunoManager):
    """Déplace les anciens sous-dossiers thématiques dans '📦 Archives anciens dossiers'."""
    root_id = mgr.root_page_id
    archive_title = "📦 Archives anciens dossiers"
    archive_id = mgr.find_or_create_child_page(root_id, archive_title, icon_emoji="📦")

    cursor = None
    legacy_pages = []
    while True:
        params = {"block_id": root_id, "page_size": 100}
        if cursor:
            params["start_cursor"] = cursor
        res = call_with_retry(mgr.client.blocks.children.list, **params)
        for b in res.get("results", []):
            if b.get("type") == "child_page" and b["id"] != archive_id:
                title = b.get("child_page", {}).get("title", "")
                if "archives anciens dossiers" not in title.lower():
                    legacy_pages.append((b["id"], title))
        if not res.get("has_more"):
            break
        cursor = res.get("next_cursor")

    if not legacy_pages:
        print("ℹ️ Aucun ancien dossier à archiver sur la page racine.")
        return

    print(f"📦 Déplacement de {len(legacy_pages)} anciens dossiers vers '{archive_title}'...")
    for pid, title in legacy_pages:
        try:
            call_with_retry(
                mgr.client.pages.move,
                page_id=pid,
                parent={"page_id": archive_id},
            )
            print(f"   ↳ Déplacé : {title}")
        except Exception as e:
            print(f"   ⚠️ Impossible de déplacer '{title}' : {e}")


def main():
    mgr = NotionImmunoManager()
    if not mgr.client:
        print("❌ Client Notion non initialisé.")
        sys.exit(1)

    # 1. Archivage propre des anciens dossiers
    archive_legacy_folders(mgr)

    # 2. Création (ou récupération) de la base inline '📰 Journal des Veilles Immunologie'
    mgr.ensure_watch_database()

    # 3. Chargement live IUIS 2024
    print("\n--- 🧬 CHARGEMENT DU CATALOGUE IUIS 2024 ---")
    iuis_rows = mgr.query_live_iuis_rows()
    print(f"📚 {len(iuis_rows)} maladies IUIS 2024 chargées.")

    # 4. Rétro-importation chronologique de toutes les semaines archivées
    digest_files = sorted(glob.glob(os.path.join(PROJECT_DIR, "archives", "digest_*.json")))
    if not digest_files:
        print("ℹ️ Aucun fichier archives/digest_*.json trouvé.")
        return

    base_url = os.getenv("PODCAST_BASE_URL", "https://f-bm.github.io/immunology-curator").rstrip("/")

    for idx, df in enumerate(digest_files):
        is_latest = idx == len(digest_files) - 1
        with open(df, "r", encoding="utf-8") as f:
            data = json.load(f)

        week_str = data.get("week") or os.path.basename(df).replace("digest_", "").replace(".json", "")
        iso_date = data.get("date")
        articles = data.get("classified_articles") or []
        overview = data.get("weekly_overview") or ""
        audio_url = f"{base_url}/archives/episode_{week_str}.mp3"

        print(f"\n=== 📥 Importation de {week_str} ({len(articles)} articles, spotlight={is_latest}) ===")
        mgr.sync_all(
            classified_articles=articles,
            iuis_rows=iuis_rows,
            week_str=week_str,
            weekly_overview=overview,
            audio_url=audio_url,
            iso_date=iso_date,
            update_spotlight=is_latest,
        )

    print("\n🎉 Migration et mise en place du tableau de bord terminées !")


if __name__ == "__main__":
    main()
