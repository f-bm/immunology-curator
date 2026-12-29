#!/usr/bin/env python3
"""
DIU Immunothérapies ciblées des maladies inflammatoires et auto-immunes (2026-2027)
Orchestrateur hebdomadaire de Deep Research Multi-Agents :
  - Stage 0 : Récupération d'un corpus PubMed vérifié (NCBI E-utilities, JIF Clarivate > 4)
  - Stage 1 : 4 sous-agents spécialisés en parallèle via Gemini Interactions API (v1/interactions,
              gemini-helium -> repli) avec Google Search grounding (PubMed JIF > 4 + PNDS français / HAS / CRI / EULAR / ACR / CRAT)
  - Stage 2 : Agent Synthétiseur Maître (gemini-4-neon -> gemini-4-carbon -> gemini-helium -> repli) fusionnant les 4 dossiers
              en une fiche clinique exhaustive structurée selon le gabarit (general / mechanism / pathology)
              avec TL;DR, tableaux comparatifs, 2 schémas Mermaid, 6 perles, 5 QCM examen,
              tableau d'audit bibliométrique JIF > 4 et références PMID vérifiées
  - Stage 3 : Vérification live des PMIDs cités, archivage Markdown local, publication dans la page
              Notion dédiée du cours et notification macOS native.
"""

import argparse
import base64
import concurrent.futures
import fcntl
import io
import json
import os
import re
import socket
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from typing import Dict, List, Optional, Tuple

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, SCRIPT_DIR)

from dotenv import load_dotenv  # noqa: E402
from notion_client import Client as NotionClient  # noqa: E402
import pubmed_jif  # noqa: E402

QUEUE_PATH = os.path.join(SCRIPT_DIR, "queue.json")
FICHES_DIR = os.path.join(SCRIPT_DIR, "fiches")
IMAGES_DIR = os.path.join(FICHES_DIR, "images")
LOCK_PATH = "/tmp/diu_immuno_weekly.lock"

with open(QUEUE_PATH, "r", encoding="utf-8") as _f:
    _INIT_Q = json.load(_f)

_parent_env = os.path.join(os.path.dirname(SCRIPT_DIR), ".env")
if os.path.exists(_INIT_Q.get("env_path") or ""):
    load_dotenv(_INIT_Q["env_path"])
elif os.path.exists(_parent_env):
    load_dotenv(_parent_env)

GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
NOTION_TOKEN = (
    os.environ.get("NOTION_API_KEY") or os.environ.get("NOTION_TOKEN") or ""
).strip()

# Option B (Hybride) :
# - Stage 1 (4 sous-agents parallèles) : Gemini Helium en #1, puis Neon / Carbon en repli
# - Stage 2 (Synthétiseur Maître) : Gemini 4 Neon / Carbon en #1/#2, puis Helium en repli
SUBAGENT_MODELS = [
    "gemini-helium",
    "gemini-4-neon",
    "gemini-4-carbon",
    "gemini-pro-latest",
    "gemini-flash-latest",
    "gemini-3.8-flash",
    "gemini-3.1-flash-lite",
]

SYNTH_MODELS = [
    "gemini-4-neon",
    "gemini-4-carbon",
    "gemini-helium",
    "gemini-pro-latest",
    "gemini-flash-latest",
    "gemini-3.8-flash",
    "gemini-3.1-flash-lite",
]

# Modèles compatibles avec generation_config.thinking_level (hors préfixe gemini-4)
THINKING_LEVEL_MODELS = {"gemini-helium"}

# Alias disponibles uniquement sur l'endpoint v1beta
V1BETA_ONLY_MODELS = {"gemini-pro-latest", "gemini-flash-latest"}

IMAGE_MODELS = [
    "gemini-nano-banana-2.1",
    "gemini-3-pro-image",
]


def log(msg: str):
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{ts}] {msg}", flush=True)


def notify_macos(title: str, subtitle: str, message: str):
    if sys.platform != "darwin":
        return
    try:
        def esc(s: str) -> str:
            return s.replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ")[:200]

        script = (
            f'display notification "{esc(message)}" '
            f'with title "{esc(title)}" '
            f'subtitle "{esc(subtitle)}"'
        )
        subprocess.run(["osascript", "-e", script], check=False, timeout=5)
    except Exception:
        pass


# ==================== GEMINI INTERACTIONS API (v1) ====================

def _ssl_context():
    cafile = os.environ.get("SSL_CERT_FILE") or os.environ.get("CURL_CA_BUNDLE")
    if cafile and os.path.exists(cafile):
        return ssl.create_default_context(cafile=cafile)
    return ssl.create_default_context()


def http_json(method: str, url: str, headers: dict, payload=None, timeout: int = 180) -> dict:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=_ssl_context()) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"HTTP {e.code} on {url}: {body[:600]}")


def extract_interaction_text(resp: dict) -> str:
    texts = []
    for step in resp.get("steps", []):
        if step.get("type") == "model_output":
            for item in step.get("content", []):
                if item.get("type") == "text" and item.get("text"):
                    texts.append(item["text"])
    if texts:
        return "\n".join(texts).strip()
    # Repli éventuel sur ancien champ outputs
    for out in resp.get("outputs", []):
        if out.get("type") == "text" and out.get("text"):
            texts.append(out["text"])
    return "\n".join(texts).strip()


def call_gemini_interactions(
    prompt: str,
    models: List[str],
    use_search: bool = True,
    system_instruction: Optional[str] = None,
    temperature: float = 0.2,
    timeout: int = 480,
    label: str = "agent",
    thinking_level: str = "medium",
) -> str:
    if not GEMINI_API_KEY:
        raise RuntimeError("GEMINI_API_KEY manquante.")

    last_err = None
    for model in models:
        api_ver = "v1beta" if model in V1BETA_ONLY_MODELS or model.endswith("-latest") else "v1"
        base_url = f"https://generativelanguage.googleapis.com/{api_ver}/interactions"
        headers = {
            "Content-Type": "application/json",
            "x-goog-api-key": GEMINI_API_KEY,
        }
        if api_ver == "v1beta":
            headers["Api-Revision"] = "2026-05-20"

        for attempt in range(2):
            gen_cfg = {}
            if model.startswith("gemini-4") or model in THINKING_LEVEL_MODELS:
                gen_cfg["thinking_level"] = thinking_level
            elif temperature is not None:
                gen_cfg["temperature"] = temperature
            payload = {
                "model": model,
                "input": prompt,
                "background": True,
                "store": True,
            }
            if gen_cfg:
                payload["generation_config"] = gen_cfg
            if system_instruction:
                payload["system_instruction"] = system_instruction
            if use_search:
                payload["tools"] = [{"type": "google_search"}]

            try:
                log(f"🤖 [{label}] Lancement background {model} ({api_ver}, search={use_search}, essai {attempt + 1})...")
                res = http_json("POST", base_url, headers, payload, timeout=45)
                iid = res.get("id")
                status = res.get("status", "")
                if not iid:
                    raise RuntimeError(f"Pas d'ID d'interaction retourné : {str(res)[:200]}")

                start_t = time.time()
                while status in ("in_progress", "queued"):
                    if time.time() - start_t > timeout:
                        try:
                            http_json("POST", f"{base_url}/{iid}/cancel", headers, {}, timeout=15)
                        except Exception:
                            pass
                        raise RuntimeError(f"Timeout polling après {timeout}s (id={iid})")
                    time.sleep(4)
                    res = http_json("GET", f"{base_url}/{iid}", headers, None, timeout=30)
                    status = res.get("status", "")

                if status != "completed":
                    raise RuntimeError(f"Statut final inattendu '{status}' (id={iid}): {str(res.get('error') or '')[:200]}")

                txt = extract_interaction_text(res)
                if txt:
                    elapsed = int(time.time() - start_t)
                    log(f"✅ [{label}] Terminé via {model} en {elapsed}s ({len(txt)} car.)")
                    return txt
                raise RuntimeError("Réponse texte vide après status=completed.")
            except Exception as e:
                last_err = e
                log(f"⚠️ [{label}] Erreur {model} (essai {attempt + 1}): {str(e)[:240]}")
                time.sleep(3 * (attempt + 1))

    raise RuntimeError(f"Échec [{label}] sur tous les modèles : {last_err}")


# ==================== CONCEPTION DES 4 SOUS-AGENTS PAR GABARIT ====================

COMMON_SYSTEM = (
    "Tu es un professeur universitaire français d'immunologie clinique, rhumatologie et médecine interne "
    "enseignant au DIU Immunothérapies ciblées (Paris-Saclay / CRI / F-CRIN Imidiate). "
    "Tu rédiges en français médical académique de très haut niveau, précis, chiffré et directement applicable au lit du malade. "
    "EXIGENCE BIBLIOGRAPHIQUE ABSOLUE : "
    "1) Ne cite que des études issues de revues indexées sur PubMed ayant un Facteur d'Impact Clarivate JCR > 4 (ou des lignes directrices officielles : PNDS français / HAS, fiches CRI, CRAT, EULAR, ACR, SFR, SNFMI, ECCO, EuroGuiDerm, ESCMID/ESGICH, EBMT, EMA/ANSM). "
    "2) N'INVENTE JAMAIS aucun PMID : n'utilise que les PMIDs explicitement présents dans le corpus PubMed vérifié fourni ou vérifiés directement via Google Search sur pubmed.ncbi.nlm.nih.gov."
)


def build_subagent_tasks(item: dict, corpus_str: str) -> List[Tuple[str, str]]:
    """Retourne les 4 (nom_sous_agent, prompt) adaptés au gabarit du cours."""
    title = item["title"]
    authors = item["authors"]
    part_label = item["part_label"]
    gl_q = item["guideline_queries"]
    tpl = item["template"]

    header = (
        f"SÉANCE DU DIU : {title}\n"
        f"PARTIE : {part_label} | INTERVENANTS : {authors}\n"
        f"REQUÊTES GUIDELINES PRIORITAIRES À RECHERCHER SUR LE WEB : {gl_q}\n\n"
        f"{corpus_str}\n\n"
        "Utilise Google Search pour compléter avec les PNDS français (HAS), fiches CRI, CRAT, EULAR/ACR/SFR/SNFMI les plus récents (2023–2026) et les essais cliniques pivots dans des revues à JIF > 4.\n\n"
    )

    if tpl == "mechanism":
        return [
            (
                "SA1_Histoire_Structure_Mecanismes",
                header
                + "MISSION DU SOUS-AGENT 1 (Histoire, Structure moléculaire & Mécanismes d'action) :\n"
                "1. **Contexte historique** : découverte de la cible, premières preuves de concept, évolution des générations de médicaments jusqu'en 2026.\n"
                "2. **Structure du médicament & Pharmacologie comparée** : détaille TOUTES les molécules commercialisées (et principales en phase III) de cette classe : architecture moléculaire (Ac monoclonal chimérique/humanisé/humain, isotype IgG1/IgG4, fragment Fab pégylé, protéine de fusion Fc, petite molécule inhibitrice sélective, CAR-T/vecteur...), affinité/cibles précises, demi-vie, métabolisme/élimination, biosimilaires disponibles.\n"
                "3. **Mécanismes d'action détaillés** : voie biologique physiologique, fixation/neutralisation (forme soluble vs membranaire, ADCC, CDC, signalisation inverse, internalisation, signalisation intracellulaire, remodelage immunitaire).\n"
                "4. Rédige le **brief scientifique détaillé d'une illustration médicale** (cellules immunitaires, membranes, récepteurs, cytokines, voies intracellulaires, sites exacts de blocage de chaque molécule et légendes en français) destinée à illustrer visuellement la physiopathologie et le mécanisme d'action (ne pas utiliser Mermaid pour ce schéma).",
            ),
            (
                "SA2_Indications_Preuves_Resistances",
                header
                + "MISSION DU SOUS-AGENT 2 (Indications, Niveaux de preuve, Efficacité & Résistances) :\n"
                "1. **Indications avec évidences et données qui supportent** : liste exhaustive des indications AMM (adultes & pédiatriques) et principales indications hors-AMM validées par PNDS/CRI/EULAR, avec les **essais cliniques pivots nommés et chiffrés** (critères principaux, taux de réponse vs placebo ou comparateur actif, revues JIF > 4 + PMIDs vérifiés).\n"
                "2. **Efficacité comparée & Mécanismes de résistance** : non-réponse primaire (endotypes inflammatoires non dépendants de la voie ciblée, biomarqueurs prédictifs), échappement secondaire (immunogénicité, anticorps anti-médicament [ADA], facteurs favorisants, rôle protecteur du méthotrexate, clairance accélérée par forte charge inflammatoire / entéropathie exsudative, *Therapeutic Drug Monitoring* [TDM] et conduite à tenir : optimisation de dose vs switch intra-classe vs swap hors-classe).",
            ),
            (
                "SA3_Prescription_CI_Tolerance_Suivi",
                header
                + "MISSION DU SOUS-AGENT 3 (Prescription, Contre-indications, Effets secondaires, Suivi & PNDS/CRI) :\n"
                "1. **Modalités de prescription et d'administration** : cadre réglementaire français (PIH, médicament d'exception, renouvellement), schémas posologiques précis (induction, entretien, formes IV/SC/PO, adaptations pédiatriques/rénales/hépatiques, stratégies d'espacement/décroissance en rémission).\n"
                "2. **Contre-indications** : absolues et relatives (infections actives/TB, insuffisance cardiaque NYHA III–IV, maladies démyélinisantes, néoplasies récentes, grossesse/allaitement selon **CRAT & EULAR 2025**, passage transplacentaire FcRn et délai des vaccins vivants chez le nouveau-né).\n"
                "3. **Effets secondaires et suivi** : bilan pré-thérapeutique complet (fiches CRI / ESCMID-ESGICH : VHB 3 marqueurs, VHC, VIH, IGRA + radio thorax, vaccins), toxicités spécifiques de classe (infections opportunistes, réactivations virales, réactions paradoxales, cytopénies, perforations, dyslipidémie, MACE/cancers...), prophylaxies anti-infectieuses & vaccinations, calendrier de surveillance clinique/biologique.\n"
                "4. Propose un **Schéma Mermaid 2** (`flowchart TD`) d'algorithme pratique de bilan pré-thérapeutique, prescription et gestion des événements indésirables/échappements.",
            ),
            (
                "SA4_Perspectives_Perles_QCM",
                header
                + "MISSION DU SOUS-AGENT 4 (Perspectives d'avenir 2024–2027, Perles Cliniques & QCM Examen DIU) :\n"
                "1. **Perspectives d'avenir (2024–2027)** : nouvelles molécules en développement (anticorps bispécifiques/trispécifiques, nanobodies, formes orales/peptides macrocycliques, nouvelles générations à demi-vie prolongée, stratégies de combinaison/induction-entretien, biomarqueurs de médecine de précision).\n"
                "2. **6 Perles cliniques & Pièges à éviter** au lit du malade (concrets, actionnables, à haute valeur pour un interniste/immunologiste/rhumatologue).\n"
                "3. **5 QCM de révision niveau Examen final du DIU Paris-Saclay/CRI** (vignettes cliniques ou pièges pharmacologiques/sécuritaires, 4 items A–D, réponse correcte unique ou clairement précisée + explication de 3–4 lignes référencée).",
            ),
        ]

    if tpl == "pathology":
        return [
            (
                "SA1_Revue_Pathologie_Rationnel",
                header
                + "MISSION DU SOUS-AGENT 1 (Courte revue de la pathologie & Rationnel physiopathologique) :\n"
                "1. **Courte revue de la pathologie** : synthèse structurée et précise (définition, épidémiologie clé, grands phénotypes / atteintes d'organes pronostiques, critères de classification récents ACR/EULAR, scores d'activité validés et définition des objectifs *Treat-to-Target* [rémission / faible niveau d'activité]).\n"
                "2. **Rationnel de traitement selon les mécanismes physiopathologiques** : relier précisément chaque axe immunopathologique clé de la maladie (immunité innée/adaptative, cytokines, LB/plasmocytes, LT, complément, voies JAK/STAT, fibrose/vasculopathie...) aux classes d'immunothérapies ciblées correspondantes et expliquer pourquoi certaines cibles échouent ou aggravent certains phénotypes.\n"
                "3. Rédige le **brief scientifique détaillé d'une illustration médicale de physiopathologie** (organe/tissu cible, cellules immunitaires impliquées, cytokines, voies de signalisation et points d'impact exacts des biothérapies/thérapies ciblées, avec légendes en français) — ne pas utiliser Mermaid pour ce schéma physiopathologique.",
            ),
            (
                "SA2_Lignes_Traitement_PNDS_Essais",
                header
                + "MISSION DU SOUS-AGENT 2 (Lignes de traitement, PNDS français, EULAR/ACR & Essais pivots) :\n"
                "1. **Lignes de traitement détaillées** appuyées sur les **PNDS français (HAS)** et les dernières recommandations **EULAR / ACR / SFR / SNFMI / ECCO / EuroGuiDerm / KDIGO** :\n"
                "   - Traitement d'induction et de 1re ligne (corticothérapie avec stratégies d'épargne cortisonique, csDMARDs/immunosuppresseurs conventionnels, place précoce des biothérapies selon sévérité/facteurs de mauvais pronostic).\n"
                "   - 2e ligne, 3e ligne et **formes réfractaires / difficiles à traiter** : choix préférentiel de la cible selon l'atteinte d'organe dominante et les comorbidités (manifestations extra-articulaires, néphrite, PID, SNC, vascularite, uvéite, MICI…).\n"
                "   - Traitement d'entretien, durée, modalités de décroissance / espacement en rémission durable.\n"
                "2. **Preuves & Essais cliniques pivots** (JIF > 4, résultats chiffrés, PMIDs vérifiés).\n"
                "3. Tableau comparatif des lignes/options thérapeutiques + **Schéma Mermaid 2** (`flowchart TD`) d'algorithme décisionnel par ligne et phénotype.",
            ),
            (
                "SA3_Tolerance_CI_Suivi",
                header
                + "MISSION DU SOUS-AGENT 3 (Effets secondaires, Contre-indications & Suivi requis) :\n"
                "1. **Effets secondaires et contre-indications spécifiques** à la prise en charge thérapeutique de cette pathologie (interactions terrain/comorbidités : risque cardiovasculaire et thromboembolique, risque infectieux et prophylaxies obligatoires [PJP, VHB, TB, zona/Shingrix, pneumocoque], néoplasies, atteinte rénale/hépatique/pulmonaire, grossesse & allaitement selon CRAT/EULAR 2025, pédiatrie/transition si applicable).\n"
                "2. **Suivi requis** : tableau cadencé pratique (Bilan pré-thérapeutique J0 | Suivi précoce M1–M3 | Suivi d'entretien M6 / annuel) détaillant les paramètres cliniques (scores d'activité), biologiques, d'imagerie, le dépistage des dommages d'organes irréversibles et la pharmacovigilance.",
            ),
            (
                "SA4_Perspectives_Perles_QCM",
                header
                + "MISSION DU SOUS-AGENT 4 (Perspectives thérapeutiques 2024–2027, Perles & QCM Examen DIU) :\n"
                "1. **Avancées récentes & Perspectives (2023–2027)** : nouvelles biothérapies/petites molécules approuvées ou en phase II/III, thérapies cellulaires (CAR-T anti-CD19/BCMA, bispécifiques *T-cell engagers*), stratégies de « reset immunitaire » et biomarqueurs prédictifs.\n"
                "2. **6 Perles cliniques & Pièges thérapeutiques** concrets au lit du malade (ex. molécule à éviter dans un phénotype donné, piège de surveillance, erreur d'escalade).\n"
                "3. **5 QCM de révision niveau Examen final du DIU Paris-Saclay/CRI** (vignettes thérapeutiques pratiques, 4 propositions A–D, réponse correcte et justification détaillée).",
            ),
        ]

    # Template "general" (Cours 01 à 06)
    return [
        (
            "SA1_Fondements_Panorama",
            header
            + "MISSION DU SOUS-AGENT 1 (Panorama global, Historique & Concepts scientifiques fondamentaux) :\n"
            "1. **Vue d'ensemble et contexte historique** du sujet du cours : évolution des concepts, classifications (bDMARDs, tsDMARDs, biosimilaires, thérapies cellulaires/géniques, outils d'évaluation ou principes pharmacologiques selon le thème).\n"
            "2. **Architecture scientifique & Fondements mécanistiques/méthodologiques** approfondis, avec données chiffrées issues de revues majeures (PubMed JIF > 4).\n"
            "3. Si le cours comporte un mécanisme physiopathologique ou immunologique (ex. cibles immunitaires, transfert transplacentaire FcRn, réponse vaccinale chez l'immunodéprimé), rédige le **brief détaillé d'une illustration médicale** (cellules, récepteurs, mécanismes, légendes françaises) ; sinon, propose un **Schéma Mermaid 1** (`flowchart TD`) de cartographie conceptuelle.",
        ),
        (
            "SA2_Cadre_Guidelines_Outils",
            header
            + "MISSION DU SOUS-AGENT 2 (Lignes directrices françaises/européennes, Cadre réglementaire & Tableaux pratiques) :\n"
            "1. **Recommandations officielles & Cadre réglementaire** : PNDS français (HAS), Commission de la Transparence / CEESP (SMR, ASMR, RDCR/QALY), ANSM, EMA, CRI (Club Rhumatismes et Inflammations), CRAT, EULAR/ACR/PReS selon le cours.\n"
            "2. **Outils concrets et tableaux comparatifs** indispensables pour la pratique clinique quotidienne (critères, scores, modalités réglementaires, tableaux par molécule ou par situation clinique).",
        ),
        (
            "SA3_Pratique_Controverses_Enjeux",
            header
            + "MISSION DU SOUS-AGENT 3 (Déclinaison pratique au lit du malade, Controverses & Enjeux) :\n"
            "1. **Conduite à tenir pratique & Situations complexes** : comment appliquer concrètement ces connaissances en consultation/hospitalisation, gestion des effets nocebo/adhésion/sécurité/cas particuliers.\n"
            "2. **Limites, débats et controverses actuelles (2023–2026)** appuyés sur des études de registre et essais récents (JIF > 4).\n"
            "3. Propose un **Schéma Mermaid 2** (`flowchart TD`) d'arbre décisionnel / parcours pratique pour le clinicien.",
        ),
        (
            "SA4_Perspectives_Perles_QCM",
            header
            + "MISSION DU SOUS-AGENT 4 (Perspectives 2024–2027, Perles Cliniques & QCM Examen DIU) :\n"
            "1. **Perspectives d'avenir (2024–2027)** : innovations majeures attendues (nouvelles classes, IA/médecine de précision, nouveaux standards EULAR/HAS, évolution des modèles d'accès et de suivi).\n"
            "2. **6 Perles cliniques & Pièges à éviter** au quotidien.\n"
            "3. **5 QCM de révision niveau Examen final du DIU Paris-Saclay/CRI** (vignettes pratiques, 4 propositions A–D, réponse correcte et justification détaillée).",
        ),
    ]


def build_synthesis_prompt(
    item: dict,
    subagent_outputs: Dict[str, str],
    corpus_articles: List[dict],
    excluded_journals: List[str],
) -> str:
    tpl = item["template"]
    today_fr = datetime.now().strftime("%d/%m/%Y")

    # Catalogue compact des PMIDs autorisés + JIFs
    allowed_refs = []
    for a in corpus_articles:
        allowed_refs.append(
            f"- PMID {a['pmid']} | {a['authors']} ({a['year']}) | {a['journal']} (JIF Clarivate: {a['jif']}) | {a['title']} | {a['url']}"
        )
    allowed_refs_str = "\n".join(allowed_refs)
    excl_str = ", ".join(excluded_journals) if excluded_journals else "revues JIF <= 4"

    dossiers = []
    for name, content in subagent_outputs.items():
        dossiers.append(f"\n==================== DOSSIER {name} ====================\n{content}")
    dossiers_str = "\n".join(dossiers)

    if tpl == "mechanism":
        plan = """
PLAN STRICT OBLIGATOIRE (Gabarit Catégorie de traitement / Mécanisme d'action) :
# Fiche DIU #{num} — {title}

> [!IMPORTANT]
> **DIU Immunothérapies ciblées (Paris-Saclay / CRI / Imidiate 2026–2027)** — {part_label} | Intervenants : {authors} | Période : {dates} | Générée le {today_fr} par Deep Research Multi-Agents (PubMed JIF > 4 & PNDS/CRI/EULAR/ACR).

> [!TIP]
> **TL;DR & Take-Home Messages**
> 5 à 6 points synthétiques décisifs pour la pratique clinique et l'examen du DIU.

## 1. Contexte historique
## 2. Structure du médicament & Pharmacologie comparée
*(Inclure un tableau Markdown comparatif complet de toutes les molécules de la classe : DCI/spécialité, structure moléculaire, cibles, demi-vie, voie d'administration, biosimilaires)*
## 3. Mécanismes d'action & Illustration médicale
*(Inclure OBLIGATOIREMENT un bloc ` ```medical-illustration ` — PAS de Mermaid — décrivant l'illustration médicale de physiopathologie & mécanisme d'action moléculaire/cellulaire avec `CAPTION:` en français et `PROMPT:` détaillé)*
## 4. Indications, Niveaux de preuve & Essais pivots
*(Inclure un tableau Markdown structuré : Indication AMM/hors-AMM | Essai pivot & résultats chiffrés | Place dans les recommandations PNDS/EULAR/ACR/CRI)*
## 5. Efficacité & Mécanismes de résistance
*(Non-réponse primaire, échappement secondaire, immunogénicité/ADA, TDM, stratégie switch/swap)*
## 6. Modalités de prescription et d'administration
*(Cadre réglementaire français PIH/médicament d'exception, posologies d'induction/entretien, espacement/décroissance)*
## 7. Contre-indications
*(Absolues, relatives, infections, néoplasies, grossesse/allaitement CRAT & EULAR 2025)*
## 8. Effets secondaires, Bilan pré-thérapeutique & Suivi (& Schéma 2)
*(Inclure un tableau de bilan pré-thérapeutique & suivi cadencé, un callout `> [!WARNING]` sur les toxicités/pièges majeurs et un bloc ` ```mermaid ` `flowchart TD` d'algorithme pratique de gestion/tolérance)*
## 9. Perspectives d'avenir (2024–2027)
## 10. Perles cliniques & Pièges à éviter (6 points numérotés)
## 11. Mini-QCM de révision — Préparation Examen DIU (5 questions)
*(Format : `### Question N — [Sujet]`, énoncé, 4 items A–D, `**Réponse correcte : X** — Explication détaillée`)*
## 12. Audit bibliométrique (PubMed JIF > 4 & Guidelines) & Références vérifiées
*(1) Un **Tableau d'audit bibliométrique** Markdown : `Revue / Organisme | JIF Clarivate vérifié (ou Statut Guideline) | Contributions majeures intégrées` listant chaque revue PubMed (strictement JIF > 4) et chaque guideline officiel (PNDS/HAS, CRI, EULAR, ACR, CRAT...) utilisé ; (2) Une note brève sur les revues JIF ≤ 4 exclues du corpus primaire ; (3) La liste numérotée des références vérifiées avec liens `[PMID: XXXXXXXX](https://pubmed.ncbi.nlm.nih.gov/XXXXXXXX/)`)*
"""
    elif tpl == "pathology":
        plan = """
PLAN STRICT OBLIGATOIRE (Gabarit Par pathologie — Principes thérapeutiques) :
# Fiche DIU #{num} — {title}

> [!IMPORTANT]
> **DIU Immunothérapies ciblées (Paris-Saclay / CRI / Imidiate 2026–2027)** — {part_label} (Principes thérapeutiques) | Intervenants : {authors} | Période : {dates} | Générée le {today_fr} par Deep Research Multi-Agents (PubMed JIF > 4 & PNDS/EULAR/ACR).

> [!TIP]
> **TL;DR & Take-Home Messages**
> 5 à 6 points synthétiques décisifs résumant la stratégie thérapeutique actuelle de la maladie.

## 1. Courte revue de la pathologie
*(Rappel concis et ciblé : définition, grands phénotypes/atteintes pronostiques, scores d'activité validés & objectifs Treat-to-Target)*
## 2. Rationnel de traitement selon les mécanismes physiopathologiques & Illustration médicale
*(Lien mécanismes immunopathologiques ↔ cibles thérapeutiques + inclure OBLIGATOIREMENT un bloc ` ```medical-illustration ` — PAS de Mermaid — décrivant l'illustration médicale physiopathologique reliant cellules, cytokines/voies et points d'impact thérapeutiques avec `CAPTION:` en français et `PROMPT:` détaillé)*
## 3. Lignes de traitement & Stratégies par phénotype (PNDS / EULAR / ACR) & Schéma 2
*(1re ligne, épargne cortisonique, 2e/3e lignes, formes sévères/réfractaires, choix selon organe/comorbidité, entretien et décroissance ; inclure un **tableau comparatif des lignes/molécules avec essais pivots** ET un bloc ` ```mermaid ` `flowchart TD` d'algorithme décisionnel thérapeutique)*
## 4. Effets secondaires & Contre-indications spécifiques
*(Inclure un callout `> [!WARNING]` sur les pièges thérapeutiques propres au terrain de cette maladie, les prophylaxies anti-infectieuses/vaccinations, la grossesse CRAT/EULAR 2025 et les molécules à éviter)*
## 5. Suivi requis (Clinique, Biologique, Imagerie & Tolérance)
*(Inclure un tableau cadencé pratique : Bilan pré-thérapeutique J0 | M1–M3 | M6 / Annuel | Seuils d'alerte & conduite à tenir)*
## 6. Perspectives thérapeutiques & Innovations (2024–2027)
## 7. Perles cliniques & Pièges thérapeutiques (6 points numérotés)
## 8. Mini-QCM de révision — Préparation Examen DIU (5 questions)
*(Format : `### Question N — [Sujet]`, énoncé, 4 items A–D, `**Réponse correcte : X** — Explication détaillée`)*
## 9. Audit bibliométrique (PubMed JIF > 4 & Guidelines) & Références vérifiées
*(1) Un **Tableau d'audit bibliométrique** Markdown : `Revue / Organisme | JIF Clarivate vérifié (ou Statut Guideline) | Contributions majeures intégrées` ; (2) Note méthodologique sur le filtre JIF > 4 ; (3) Liste numérotée des références vérifiées avec liens `[PMID: XXXXXXXX](https://pubmed.ncbi.nlm.nih.gov/XXXXXXXX/)`)*
"""
    else:
        plan = """
PLAN STRICT OBLIGATOIRE (Gabarit Cours général — Revue globale structurée) :
# Fiche DIU #{num} — {title}

> [!IMPORTANT]
> **DIU Immunothérapies ciblées (Paris-Saclay / CRI / Imidiate 2026–2027)** — {part_label} | Intervenants : {authors} | Période : {dates} | Générée le {today_fr} par Deep Research Multi-Agents (PubMed JIF > 4 & HAS/CRI/EULAR/ACR).

> [!TIP]
> **TL;DR & Take-Home Messages**
> 5 à 6 points synthétiques décisifs résumant les grands enjeux du cours pour la pratique clinique et l'examen du DIU.

## 1. Vue d'ensemble & Contexte historique / conceptuel
## 2. Revue globale structurée du sujet & Illustration / Schéma 1
*(Synthèse approfondie organisée en sous-sections thématiques claires. Si ce schéma illustre un mécanisme physiopathologique ou immunologique — ex. cibles cellulaires/cytokiniques, passage placentaire FcRn, réponse vaccinale — utiliser OBLIGATOIREMENT un bloc ` ```medical-illustration ` plutôt que Mermaid ; sinon, utiliser un bloc ` ```mermaid ` `flowchart TD`)*
## 3. Cadre réglementaire, Lignes directrices (HAS / PNDS / CRI / EULAR / CRAT) & Tableau comparatif
*(Inclure un ou deux tableaux Markdown synthétiques directement utilisables en pratique)*
## 4. Applications pratiques au lit du malade, Controverses & Schéma 2
*(Inclure un callout `> [!WARNING]` sur les écueils majeurs et un bloc ` ```mermaid ` `flowchart TD` d'arbre décisionnel / démarche pratique)*
## 5. Perspectives d'avenir & Données récentes (2024–2027)
## 6. Perles cliniques & Pièges à éviter (6 points numérotés)
## 7. Mini-QCM de révision — Préparation Examen DIU (5 questions)
*(Format : `### Question N — [Sujet]`, énoncé, 4 items A–D, `**Réponse correcte : X** — Explication détaillée`)*
## 8. Audit bibliométrique (PubMed JIF > 4 & Guidelines) & Références vérifiées
*(1) Un **Tableau d'audit bibliométrique** Markdown : `Revue / Organisme | JIF Clarivate vérifié (ou Statut Guideline) | Contributions majeures intégrées` ; (2) Note méthodologique sur le filtre JIF > 4 ; (3) Liste numérotée des références vérifiées avec liens `[PMID: XXXXXXXX](https://pubmed.ncbi.nlm.nih.gov/XXXXXXXX/)`)*
"""

    plan_filled = plan.format(
        num=item["num"],
        title=item["title"],
        part_label=item["part_label"],
        authors=item["authors"],
        dates=item["dates"],
        today_fr=today_fr,
    )

    return f"""Tu es l'éditeur en chef chargé de fusionner les 4 dossiers de recherche de tes sous-agents spécialisés en UNE SEULE fiche clinique exhaustive, cohérente, rigoureuse et sans redondance en français.

{plan_filled}

RÈGLES DE QUALITÉ & SYNTAXE STRICTES :
1. **Zéro PMID inventé** : Pour les références PubMed, utilise UNIQUEMENT les PMIDs du corpus vérifié ci-dessous (et mentionne les lignes directrices PNDS/HAS/CRI/EULAR/ACR/CRAT/EMA par leur intitulé exact et année sans inventer de faux PMID).
2. **Revues PubMed strictement JIF > 4** : Le tableau d'audit bibliométrique doit reprendre les JIF Clarivate exacts du corpus vérifié ci-dessous. Mentionne brièvement le filtre méthodologique (ex. exclusion du corpus primaire des revues JIF ≤ 4 comme : {excl_str}).
3. **Illustrations médicales pour toute physiopathologie (et Mermaid uniquement pour les algorithmes décisionnels)** :
   - Pour tout schéma de physiopathologie ou de mécanisme d'action moléculaire/cellulaire, NE PAS utiliser Mermaid : produire un bloc exact :
     ```medical-illustration
     CAPTION: Légende scientifique concise en français (1 phrase) qui apparaîtra sous la figure.
     PROMPT: Detailed vector medical textbook illustration in Nature Reviews Immunology and NEJM style on a pure white background, 16:9 widescreen layout. Show [exact immune cells, cell membranes, receptors, cytokines, intracellular signaling pathways, drug molecules and inhibitory T-bars]. All text labels MUST be short, crisp, high-contrast French medical labels with exact spelling: [list the 8-12 key French labels]. Clean flat scientific shading, clear visual hierarchy, publication quality, no clutter.
     ```
   - Pour les algorithmes décisionnels cliniques (lignes de traitement, bilan/suivi, conduite à tenir), utiliser ` ```mermaid ` `flowchart TD` en mettant TOUS les labels entre guillemets doubles (`A["Texte (détail)"]`), sans aucun tag HTML, avec `\n` pour les retours à la ligne.
4. **Markdown propre pour Notion** : Titres `#`, `##`, `###`, callouts `> [!IMPORTANT]`, `> [!TIP]`, `> [!WARNING]`, tableaux pipe Markdown propres, gras `**...**`, italique `*...*`. Pas de balises HTML brutes. Ne mets aucun commentaire introductif ou conclusif avant `# Fiche DIU` ou après la dernière référence.

=== RÉFÉRENCES PUBMED VÉRIFIÉES AUTORISÉES (JIF CLARIVATE > 4) ===
{allowed_refs_str}

=== DOSSIERS DES 4 SOUS-AGENTS ===
{dossiers_str}
"""


# ==================== ILLUSTRATIONS MÉDICALES (NANO BANANA 2.1) ====================

def generate_medical_illustration(prompt_text: str, out_prefix: str) -> Tuple[str, str]:
    """
    Génère une illustration médicale 2K (16:9) via Gemini Interactions API (gemini-nano-banana-2.1)
    et la sauvegarde dans fiches/images/. Retourne (abs_path, mime_type).
    """
    if not GEMINI_API_KEY:
        raise RuntimeError("GEMINI_API_KEY manquante.")

    headers = {
        "Content-Type": "application/json",
        "x-goog-api-key": GEMINI_API_KEY,
    }
    base_url = "https://generativelanguage.googleapis.com/v1/interactions"

    enriched_prompt = (
        "Publication-grade vector medical textbook illustration in Nature Reviews Immunology / NEJM style "
        "on a clean pure white background, 16:9 widescreen horizontal layout, sharp vector linework, "
        "soft scientific color palette, anatomically and immunologically accurate cellular membranes, "
        "receptors, cytokines, signaling cascades, and therapeutic blockade sites. "
        "All text labels MUST be clean, legible, accurately spelled French scientific terms. "
        "No watermarks, no decorative borders.\n\n"
        + prompt_text.strip()
    )

    os.makedirs(IMAGES_DIR, exist_ok=True)
    last_err = None
    for model in IMAGE_MODELS:
        for attempt in range(2):
            payload = {
                "model": model,
                "input": enriched_prompt,
                "response_format": {
                    "type": "image",
                    "aspect_ratio": "16:9",
                    "image_size": "2K",
                },
                "background": True,
                "store": True,
            }
            try:
                log(f"🎨 [Medical_Illustration] Génération {out_prefix} via {model} (essai {attempt + 1})...")
                res = http_json("POST", base_url, headers, payload, timeout=45)
                iid = res.get("id")
                status = res.get("status", "")
                if not iid:
                    raise RuntimeError(f"Pas d'ID retourné : {str(res)[:200]}")

                start_t = time.time()
                while status in ("in_progress", "queued"):
                    if time.time() - start_t > 240:
                        raise RuntimeError(f"Timeout génération image après 240s (id={iid})")
                    time.sleep(3)
                    res = http_json("GET", f"{base_url}/{iid}", headers, None, timeout=30)
                    status = res.get("status", "")

                if status != "completed":
                    raise RuntimeError(f"Statut final image '{status}' (id={iid})")

                img_b64 = None
                mime_type = "image/jpeg"
                for step in res.get("steps", []):
                    if step.get("type") == "model_output":
                        for item in step.get("content", []):
                            if item.get("type") == "image" and item.get("data"):
                                img_b64 = item["data"]
                                mime_type = item.get("mime_type") or "image/jpeg"
                                break
                    if img_b64:
                        break

                if not img_b64:
                    raise RuntimeError("Aucune donnée image trouvée dans la réponse.")

                img_bytes = base64.b64decode(img_b64)
                ext = ".png" if "png" in mime_type.lower() else ".jpg"
                abs_path = os.path.join(IMAGES_DIR, f"{out_prefix}{ext}")
                with open(abs_path, "wb") as f:
                    f.write(img_bytes)
                elapsed = int(time.time() - start_t)
                log(f"✅ [Medical_Illustration] Image générée ({len(img_bytes) // 1024} KB, {mime_type}) en {elapsed}s -> {abs_path}")
                return abs_path, mime_type
            except Exception as e:
                last_err = e
                log(f"⚠️ [Medical_Illustration] Erreur {model} (essai {attempt + 1}): {str(e)[:220]}")
                time.sleep(3 * (attempt + 1))

    raise RuntimeError(f"Échec génération illustration médicale : {last_err}")


def render_medical_illustrations(md_text: str, course_num: str) -> Tuple[str, Dict[str, dict]]:
    """
    Détecte tous les blocs ```medical-illustration ... ``` dans la fiche,
    génère les illustrations médicales correspondantes et remplace chaque bloc
    par un lien image Markdown local ![caption](images/cours_XX_figN.jpg).
    """
    pattern = re.compile(r"```medical-illustration\s*\n(.*?)\n```", re.DOTALL)
    generated: Dict[str, dict] = {}
    counter = [0]

    def _replace(match):
        counter[0] += 1
        idx = counter[0]
        raw_body = match.group(1).strip()

        caption = f"Illustration médicale — Physiopathologie & Mécanismes d'action (Cours {course_num})"
        prompt_text = raw_body
        cap_m = re.search(r"^CAPTION\s*:\s*(.+)$", raw_body, re.MULTILINE | re.IGNORECASE)
        if cap_m:
            caption = cap_m.group(1).strip()
        prm_m = re.search(r"PROMPT\s*:\s*(.+)$", raw_body, re.DOTALL | re.IGNORECASE)
        if prm_m:
            prompt_text = prm_m.group(1).strip()

        out_prefix = f"cours_{course_num}_fig{idx}"
        try:
            abs_path, mime_type = generate_medical_illustration(prompt_text, out_prefix)
            rel_path = f"images/{os.path.basename(abs_path)}"
            generated[rel_path] = {
                "abs_path": abs_path,
                "mime_type": mime_type,
                "caption": caption,
            }
            safe_cap = caption.replace("[", "(").replace("]", ")")
            return f"![{safe_cap}]({rel_path})"
        except Exception as e:
            log(f"⚠️ Illustration fig{idx} non générée ({e}), conservation en encadré descriptif.")
            return f"> [!NOTE]\n> **Illustration médicale (génération différée) — {caption}**\n> {prompt_text[:600]}"

    updated_md = pattern.sub(_replace, md_text)
    return updated_md, generated


def upload_image_to_notion(abs_path: str, mime_type: str) -> str:
    """Téléverse une image locale dans Notion via l'API native file_uploads."""
    client = NotionClient(auth=NOTION_TOKEN)
    filename = os.path.basename(abs_path)
    with open(abs_path, "rb") as f:
        img_bytes = f.read()

    for attempt in range(4):
        try:
            fu = client.file_uploads.create(
                mode="single_part",
                filename=filename,
                content_type=mime_type,
            )
            fu_id = fu["id"]
            bio = io.BytesIO(img_bytes)
            bio.name = filename
            client.file_uploads.send(fu_id, file=(filename, bio, mime_type))
            log(f"🖼️ Image téléversée nativement sur Notion : {filename} ({fu_id})")
            return fu_id
        except Exception as e:
            if attempt == 3:
                raise
            log(f"⚠️ Retry upload image Notion ({attempt + 1}): {e}")
            time.sleep(2 * (attempt + 1))
    raise RuntimeError(f"Échec upload image Notion : {filename}")


# ==================== VÉRIFICATION POST-GÉNÉRATION DES PMIDS ====================

def audit_and_clean_pmids(md_text: str, known_corpus: List[dict]) -> Tuple[str, int, int]:
    """Vérifie tous les PMIDs cités dans la fiche contre le corpus et PubMed en direct."""
    known_ids = {a["pmid"] for a in known_corpus}
    cited = sorted(set(re.findall(r"PMID[:\s]+(\d{6,9})", md_text)))
    unknown = [p for p in cited if p not in known_ids]

    verified_extra = {}
    if unknown:
        log(f"🔎 Vérification live PubMed de {len(unknown)} PMID(s) hors corpus initial...")
        try:
            verified_extra = pubmed_jif.verify_pmids_live(unknown)
        except Exception as e:
            log(f"⚠️ Erreur vérification live PMIDs : {e}")

    invalid = []
    for p in unknown:
        art = verified_extra.get(p)
        if not art or not art.get("title"):
            invalid.append(p)

    cleaned = md_text
    for bad_pmid in invalid:
        log(f"🧹 Suppression d'un PMID non vérifié : {bad_pmid}")
        cleaned = re.sub(
            rf"\[PMID:\s*{bad_pmid}\]\(https?://[^)]+\)",
            "(référence guideline / à vérifier)",
            cleaned,
        )
        cleaned = re.sub(rf"PMID[:\s]+{bad_pmid}", "(réf. non indexée PMID)", cleaned)

    valid_count = len(cited) - len(invalid)
    return cleaned, valid_count, len(invalid)


# ==================== CONVERSION MARKDOWN -> BLOCS NOTION ====================

def notion_headers() -> dict:
    return {
        "Authorization": f"Bearer {NOTION_TOKEN}",
        "Notion-Version": "2022-06-28",
        "Content-Type": "application/json",
    }


def notion_req(method: str, path: str, payload=None) -> dict:
    for attempt in range(4):
        try:
            return http_json(
                method,
                f"https://api.notion.com/v1{path}",
                notion_headers(),
                payload,
                timeout=60,
            )
        except Exception as e:
            if attempt == 3:
                raise
            time.sleep(2.0 * (attempt + 1))
    return {}


def parse_rich_text(text: str) -> list:
    if not text:
        return []
    pattern = re.compile(
        r"(\*\*\*[^*\n]+?\*\*\*|\*\*[^*\n]+?\*\*|\*[^*\n]+?\*|`[^`\n]+?`|\[[^\]]+?\]\(https?://[^)]+?\))"
    )
    parts = []
    pos = 0
    for m in pattern.finditer(text):
        if m.start() > pos:
            parts.append((text[pos : m.start()], {}, None))
        tok = m.group(0)
        if tok.startswith("***") and tok.endswith("***"):
            parts.append((tok[3:-3], {"bold": True, "italic": True}, None))
        elif tok.startswith("**") and tok.endswith("**"):
            parts.append((tok[2:-2], {"bold": True}, None))
        elif tok.startswith("*") and tok.endswith("*"):
            parts.append((tok[1:-1], {"italic": True}, None))
        elif tok.startswith("`") and tok.endswith("`"):
            parts.append((tok[1:-1], {"code": True}, None))
        elif tok.startswith("["):
            lm = re.match(r"\[([^\]]+?)\]\((https?://[^)]+?)\)", tok)
            if lm:
                parts.append((lm.group(1), {}, lm.group(2)))
            else:
                parts.append((tok, {}, None))
        pos = m.end()
    if pos < len(text):
        parts.append((text[pos:], {}, None))

    rich = []
    for content, ann, link in parts:
        for i in range(0, len(content), 1850):
            chunk = content[i : i + 1850]
            if not chunk:
                continue
            obj = {"type": "text", "text": {"content": chunk}}
            if link:
                obj["text"]["link"] = {"url": link}
            if ann:
                obj["annotations"] = ann
            rich.append(obj)
    return rich[:95]


def md_to_notion_blocks(md_text: str, uploaded_images: Optional[Dict[str, str]] = None) -> list:
    uploaded_images = uploaded_images or {}
    lines = md_text.splitlines()
    blocks = []
    i, n = 0, len(lines)
    while i < n:
        line = lines[i]
        stripped = line.strip()
        if not stripped:
            i += 1
            continue
        if stripped == "---":
            blocks.append({"object": "block", "type": "divider", "divider": {}})
            i += 1
            continue
        img_m = re.match(r"^!\[([^\]]*)\]\(([^)]+)\)$", stripped)
        if img_m:
            caption = img_m.group(1).strip()
            img_ref = img_m.group(2).strip()
            if img_ref in uploaded_images:
                blocks.append({
                    "object": "block",
                    "type": "image",
                    "image": {
                        "type": "file_upload",
                        "file_upload": {"id": uploaded_images[img_ref]},
                        "caption": parse_rich_text(caption[:1800]) if caption else [],
                    },
                })
                i += 1
                continue
            elif img_ref.startswith("http://") or img_ref.startswith("https://"):
                blocks.append({
                    "object": "block",
                    "type": "image",
                    "image": {
                        "type": "external",
                        "external": {"url": img_ref},
                        "caption": parse_rich_text(caption[:1800]) if caption else [],
                    },
                })
                i += 1
                continue
        if stripped.startswith("```"):
            lang = stripped[3:].strip().lower() or "plain text"
            code_lines = []
            i += 1
            while i < n and not lines[i].strip().startswith("```"):
                code_lines.append(lines[i])
                i += 1
            i += 1
            code_str = "\n".join(code_lines)
            notion_lang = "mermaid" if lang == "mermaid" else "plain text"
            rich_code = [
                {"type": "text", "text": {"content": code_str[k : k + 1850]}}
                for k in range(0, len(code_str), 1850)
            ]
            blocks.append({
                "object": "block",
                "type": "code",
                "code": {
                    "rich_text": rich_code or [{"type": "text", "text": {"content": ""}}],
                    "language": notion_lang,
                },
            })
            continue
        if stripped.startswith(">"):
            q_lines = []
            while i < n and lines[i].strip().startswith(">"):
                q_lines.append(lines[i].strip()[1:].strip())
                i += 1
            icon, color = "💡", "blue_background"
            if q_lines and q_lines[0].startswith("[!"):
                tag = q_lines[0].upper()
                q_lines = q_lines[1:]
                if "IMPORTANT" in tag:
                    icon, color = "🎓", "purple_background"
                elif "TIP" in tag:
                    icon, color = "⚡", "blue_background"
                elif "WARNING" in tag or "CAUTION" in tag:
                    icon, color = "⚠️", "yellow_background"
            body = "\n".join(l for l in q_lines if l).strip()
            blocks.append({
                "object": "block",
                "type": "callout",
                "callout": {
                    "rich_text": parse_rich_text(body[:1900]),
                    "icon": {"type": "emoji", "emoji": icon},
                    "color": color,
                },
            })
            continue
        if stripped.startswith("|") and "|" in stripped[1:]:
            tbl_lines = []
            while i < n and lines[i].strip().startswith("|"):
                tbl_lines.append(lines[i].strip())
                i += 1
            rows = []
            for tl in tbl_lines:
                cells = [c.strip() for c in tl.strip("|").split("|")]
                if all(re.match(r"^:?-+:?$", c) for c in cells if c != ""):
                    continue
                rows.append(cells)
            if rows:
                width = max(len(r) for r in rows)
                # Notion autorise max 100 lignes par bloc table
                t_rows = []
                for r in rows[:95]:
                    padded = r + [""] * (width - len(r))
                    t_rows.append({
                        "object": "block",
                        "type": "table_row",
                        "table_row": {"cells": [parse_rich_text(c[:1800]) for c in padded[:width]]},
                    })
                blocks.append({
                    "object": "block",
                    "type": "table",
                    "table": {
                        "table_width": width,
                        "has_column_header": True,
                        "has_row_header": False,
                        "children": t_rows,
                    },
                })
            continue
        if stripped.startswith("### "):
            blocks.append({
                "object": "block",
                "type": "heading_3",
                "heading_3": {"rich_text": parse_rich_text(stripped[4:].strip())},
            })
            i += 1
            continue
        if stripped.startswith("## "):
            blocks.append({
                "object": "block",
                "type": "heading_2",
                "heading_2": {"rich_text": parse_rich_text(stripped[3:].strip())},
            })
            i += 1
            continue
        if stripped.startswith("# "):
            blocks.append({
                "object": "block",
                "type": "heading_1",
                "heading_1": {"rich_text": parse_rich_text(stripped[2:].strip())},
            })
            i += 1
            continue
        if re.match(r"^[-*] ", stripped):
            blocks.append({
                "object": "block",
                "type": "bulleted_list_item",
                "bulleted_list_item": {"rich_text": parse_rich_text(stripped[2:].strip())},
            })
            i += 1
            continue
        nm = re.match(r"^\d+\.\s+(.*)$", stripped)
        if nm:
            blocks.append({
                "object": "block",
                "type": "numbered_list_item",
                "numbered_list_item": {"rich_text": parse_rich_text(nm.group(1).strip())},
            })
            i += 1
            continue
        blocks.append({
            "object": "block",
            "type": "paragraph",
            "paragraph": {"rich_text": parse_rich_text(stripped)},
        })
        i += 1
    return blocks


def publish_to_notion_page(
    page_id: str,
    item: dict,
    md_text: str,
    generated_images: Optional[Dict[str, dict]] = None,
):
    if not NOTION_TOKEN:
        raise RuntimeError("NOTION_API_KEY / NOTION_TOKEN manquant.")

    uploaded_images: Dict[str, str] = {}
    for rel_path, meta in (generated_images or {}).items():
        fu_id = upload_image_to_notion(meta["abs_path"], meta["mime_type"])
        uploaded_images[rel_path] = fu_id

    # Mettre à jour le callout de statut initial (s'il existe) et éviter les doublons si --force
    existing = notion_req("GET", f"/blocks/{page_id}/children?page_size=100")
    results = existing.get("results", [])
    if results:
        first = results[0]
        if first.get("type") == "callout":
            today_str = datetime.now().strftime("%d/%m/%Y")
            new_status = (
                f"{item['part_label']} · Intervenants : {item['authors']} · "
                f"Dates : {item['dates']} · Statut : ✅ Fiche Deep Research publiée le {today_str}"
            )
            notion_req(
                "PATCH",
                f"/blocks/{first['id']}",
                {
                    "callout": {
                        "rich_text": parse_rich_text(new_status),
                        "icon": {"type": "emoji", "emoji": "✅"},
                        "color": "green_background",
                    }
                },
            )

    blocks = [{"object": "block", "type": "divider", "divider": {}}] + md_to_notion_blocks(
        md_text, uploaded_images=uploaded_images
    )
    log(f"📤 Publication de {len(blocks)} blocs dans la page Notion {page_id}...")
    for i in range(0, len(blocks), 75):
        batch = blocks[i : i + 75]
        notion_req("PATCH", f"/blocks/{page_id}/children", {"children": batch})
        time.sleep(0.35)


# ==================== ORCHESTRATION PRINCIPALE ====================

def run_course(item: dict, queue: dict, dry_run: bool = False):
    log("=" * 72)
    log(f"🎓 DÉMARRAGE DEEP RESEARCH MULTI-AGENTS — {item['title']}")
    log(f"📂 Gabarit : {item['template']} | Partie : {item['part_label']} | Intervenants : {item['authors']}")
    log("=" * 72)

    # STAGE 0 : Corpus PubMed JIF > 4 réel
    log("📚 [Stage 0] Interrogation NCBI PubMed E-utilities + filtre strict Clarivate JIF > 4...")
    corpus_articles, excluded_journals = pubmed_jif.retrieve_jif_filtered_corpus(
        item["pubmed_queries"], max_articles=28
    )
    log(f"✅ [Stage 0] {len(corpus_articles)} articles PubMed vérifiés (JIF > 4) retenus.")
    corpus_str = pubmed_jif.format_corpus_for_prompt(corpus_articles)

    # STAGE 1 : 4 sous-agents parallèles (Deep Research avec Google Search grounding)
    tasks = build_subagent_tasks(item, corpus_str)
    subagent_outputs: Dict[str, str] = {}
    log(f"🚀 [Stage 1] Lancement en parallèle de {len(tasks)} sous-agents Deep Research...")

    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as executor:
        future_map = {
            executor.submit(
                call_gemini_interactions,
                prompt,
                SUBAGENT_MODELS,
                True,
                COMMON_SYSTEM,
                0.2,
                240,
                name,
                "high",
            ): name
            for name, prompt in tasks
        }
        for fut in concurrent.futures.as_completed(future_map):
            name = future_map[fut]
            subagent_outputs[name] = fut.result()

    # Préserver l'ordre logique SA1 -> SA4
    ordered_outputs = {name: subagent_outputs[name] for name, _ in tasks}
    log("✅ [Stage 1] Les 4 sous-agents ont terminé leur recherche.")

    # STAGE 2 : Synthétiseur Maître
    log("🧠 [Stage 2] Synthèse unifiée par l'agent éditeur maître...")
    synth_prompt = build_synthesis_prompt(item, ordered_outputs, corpus_articles, excluded_journals)
    fiche_md = call_gemini_interactions(
        synth_prompt,
        SYNTH_MODELS,
        use_search=False,
        system_instruction=COMMON_SYSTEM,
        temperature=0.15,
        timeout=300,
        label="Master_Synthesizer",
        thinking_level="medium",
    )
    # Nettoyage éventuel d'un bloc ```markdown englobant
    fiche_md = re.sub(r"^```(?:markdown|md)?\s*\n", "", fiche_md.strip())
    fiche_md = re.sub(r"\n```\s*$", "", fiche_md).strip()

    # STAGE 3 : Audit live des PMIDs + Illustrations médicales 2K + Archive locale + Notion
    fiche_md, valid_pmids, removed_pmids = audit_and_clean_pmids(fiche_md, corpus_articles)
    log(f"🔍 [Stage 3] Audit PMIDs : {valid_pmids} PMIDs vérifiés, {removed_pmids} retirés.")

    fiche_md, generated_images = render_medical_illustrations(fiche_md, item["num"])
    if generated_images:
        log(f"🎨 [Stage 3] {len(generated_images)} illustration(s) médicale(s) 2K générée(s).")

    os.makedirs(FICHES_DIR, exist_ok=True)
    slug = re.sub(r"[^a-z0-9]+", "_", item["title"].lower()).strip("_")[:60]
    md_path = os.path.join(FICHES_DIR, f"cours_{item['num']}_{slug}.md")
    with open(md_path, "w", encoding="utf-8") as f:
        f.write(fiche_md)
    log(f"💾 Fiche archivée localement : {md_path}")

    notion_url = f"https://app.notion.com/p/{item['notion_page_id'].replace('-', '')}"
    if not dry_run:
        publish_to_notion_page(
            item["notion_page_id"],
            item,
            fiche_md,
            generated_images=generated_images,
        )
        log(f"✅ Publié dans Notion : {notion_url}")
        item["status"] = "done"
        item["completed_at"] = datetime.now().strftime("%Y-%m-%d")
        item["verified_pmids"] = valid_pmids
        with open(QUEUE_PATH, "w", encoding="utf-8") as f:
            json.dump(queue, f, indent=2, ensure_ascii=False)
        notify_macos(
            "🎓 DIU Immunothérapies — Fiche publiée",
            item["title"],
            f"{valid_pmids} PMIDs JIF>4 vérifiés · Publiée dans Notion",
        )
    else:
        log("⏭️ Mode DRY-RUN : écriture Notion ignorée.")

    log("🎉 TERMINÉ AVEC SUCCÈS !")
    return md_path, notion_url, valid_pmids


def sync_queue_order_from_notion(queue: dict) -> bool:
    """Réaligne l'ordre de queue['items'] sur l'ordre réel des sous-pages dans Notion."""
    hub_id = queue.get("hub_page_id")
    if not hub_id or not NOTION_TOKEN:
        return False
    try:
        ordered_ids = []
        cursor = None
        while True:
            path = f"/blocks/{hub_id}/children?page_size=100"
            if cursor:
                path += f"&start_cursor={cursor}"
            res = notion_req("GET", path)
            for blk in res.get("results", []):
                if blk.get("type") == "child_page":
                    ordered_ids.append(blk["id"].replace("-", ""))
            if not res.get("has_more"):
                break
            cursor = res.get("next_cursor")

        if not ordered_ids:
            return False

        rank = {pid: idx for idx, pid in enumerate(ordered_ids)}
        old_order = [it["notion_page_id"] for it in queue["items"]]
        queue["items"].sort(
            key=lambda it: rank.get(it["notion_page_id"].replace("-", ""), 10**6)
        )
        new_order = [it["notion_page_id"] for it in queue["items"]]
        if new_order != old_order:
            log("🔄 Ordre des séances resynchronisé automatiquement depuis Notion.")
            with open(QUEUE_PATH, "w", encoding="utf-8") as f:
                json.dump(queue, f, indent=2, ensure_ascii=False)
            return True
    except Exception as e:
        log(f"⚠️ Synchronisation ordre Notion ignorée ({e})")
    return False


def wait_for_network(max_wait_s: int = 180, poll_s: int = 10) -> bool:
    """Attend la disponibilité du réseau avant d'appeler PubMed / Gemini / Notion."""
    deadline = time.time() + max_wait_s
    first_try = True
    while True:
        try:
            req = urllib.request.Request(
                "https://generativelanguage.googleapis.com",
                method="HEAD",
            )
            urllib.request.urlopen(req, timeout=5, context=_ssl_context())
            return True
        except urllib.error.HTTPError:
            # Toute réponse HTTP (ex. 404) prouve que DNS + TLS + réseau sont prêts
            return True
        except Exception:
            if time.time() >= deadline:
                return False
            if first_try:
                log("📡 Réseau non encore disponible (réveil Mac ?), attente reconnexion Wi-Fi...")
                first_try = False
            time.sleep(poll_s)


def main():
    parser = argparse.ArgumentParser(description="Générateur quotidien DIU Immunothérapies ciblées")
    parser.add_argument("--course", help="Numéro précis de cours à traiter (ex: 01, 07, 17)")
    parser.add_argument("--dry-run", action="store_true", help="Génère le Markdown local sans écrire dans Notion")
    parser.add_argument("--force", action="store_true", help="Autorise à regénérer un cours déjà marqué 'done'")
    parser.add_argument(
        "--daily-auto",
        action="store_true",
        help="Mode LaunchAgent quotidien : max 1 cours/jour à partir de 08h00 avec rattrapage automatique dès que le Wi-Fi revient",
    )
    args = parser.parse_args()

    os.makedirs(os.path.dirname(LOCK_PATH), exist_ok=True)
    lock_fd = open(LOCK_PATH, "w")
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        log("⏳ Une autre exécution est déjà en cours, arrêt.")
        sys.exit(0)

    try:
        with open(QUEUE_PATH, "r", encoding="utf-8") as f:
            queue = json.load(f)

        if args.daily_auto and not args.course:
            now_local = datetime.now()
            if now_local.hour < 8:
                sys.exit(0)
            today_str = now_local.strftime("%Y-%m-%d")
            if any(it.get("completed_at") == today_str for it in queue["items"]):
                sys.exit(0)
            if not wait_for_network(max_wait_s=120, poll_s=10):
                log("📡 Réseau indisponible sur ce créneau — nouvelle tentative automatique dans 30 min.")
                sys.exit(0)
        elif not args.dry_run:
            if not wait_for_network(max_wait_s=60, poll_s=5):
                raise RuntimeError("Réseau indisponible (impossible de joindre generativelanguage.googleapis.com).")

        sync_queue_order_from_notion(queue)

        target = None
        if args.course:
            num = args.course.zfill(2)
            for it in queue["items"]:
                if it["num"] == num:
                    if it["status"] == "done" and not args.force:
                        log(f"ℹ️ Le Cours {num} est déjà terminé (utiliser --force pour regénérer).")
                        return
                    target = it
                    break
            if not target:
                raise ValueError(f"Cours {num} introuvable dans queue.json")
        else:
            pending = [it for it in queue["items"] if it["status"] == "pending"]
            if not pending:
                log("🏆 Toutes les fiches du DIU sont déjà générées !")
                return
            target = pending[0]

        run_course(target, queue, dry_run=args.dry_run)
    except Exception as e:
        log(f"❌ ERREUR FATALE : {e}")
        notify_macos("⚠️ DIU Immunothérapies — Erreur", "Génération quotidienne", str(e)[:180])
        raise
    finally:
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        lock_fd.close()


if __name__ == "__main__":
    main()
