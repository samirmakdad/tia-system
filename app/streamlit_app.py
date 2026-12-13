# -*- coding: utf-8 -*-
"""
Interface Streamlit du projet « Test Impact Analysis » (TIA).

L'interface ne parle QU'À l'API FastAPI (app/main.py) : aucune connexion directe
à Neo4j ni à MongoDB.

Lancement :
    streamlit run app/streamlit_app.py
URL de l'API configurable via la variable d'environnement TIA_API_URL
(par défaut http://localhost:8000).
"""

from __future__ import annotations

import json
import os
from datetime import datetime

import pandas as pd
import requests
import streamlit as st

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
API_URL = os.getenv("TIA_API_URL", "http://localhost:8000").rstrip("/")
TIMEOUT_SEC = 15

# Couleurs de fond des lignes du tableau (teintes douces, lisibles en clair/sombre)
COULEURS = {
    "rouge": "background-color: rgba(220, 38, 38, 0.25)",
    "orange": "background-color: rgba(234, 140, 0, 0.25)",
    "vert": "background-color: rgba(22, 163, 74, 0.22)",
}
COULEUR_PAR_SEVERITE = {"Bloquante": "rouge", "Majeure": "orange", "Mineure": "vert"}

st.set_page_config(page_title="Test Impact Analysis", page_icon="🔍", layout="wide")


# ---------------------------------------------------------------------------
# Accès à l'API (toutes les erreurs sont converties en messages français)
# ---------------------------------------------------------------------------
class ErreurAPI(Exception):
    """Erreur lisible par l'utilisateur lors d'un appel à l'API."""


def appeler_api(methode: str, chemin: str, corps: dict | None = None) -> dict | list:
    """Appelle l'API FastAPI et retourne le JSON, ou lève ErreurAPI avec un message clair."""
    url = f"{API_URL}{chemin}"
    try:
        reponse = requests.request(methode, url, json=corps, timeout=TIMEOUT_SEC)
    except requests.ConnectionError:
        raise ErreurAPI(
            f"Impossible de joindre l'API sur {API_URL}. "
            "Vérifiez qu'elle est lancée : `uvicorn app.main:app --reload`."
        )
    except requests.Timeout:
        raise ErreurAPI(f"L'API n'a pas répondu en moins de {TIMEOUT_SEC} secondes ({url}).")
    except requests.RequestException as erreur:
        raise ErreurAPI(f"Erreur réseau lors de l'appel à {url} : {erreur}")

    if not reponse.ok:
        # FastAPI renvoie {"detail": "..."} pour les erreurs (404, 503, ...)
        try:
            detail = reponse.json().get("detail", reponse.text)
        except ValueError:
            detail = reponse.text
        messages = {
            404: "Élément introuvable",
            422: "Requête invalide",
            503: "Base de données indisponible côté API",
        }
        prefixe = messages.get(reponse.status_code, f"Erreur {reponse.status_code} de l'API")
        raise ErreurAPI(f"{prefixe} : {detail}")

    try:
        return reponse.json()
    except ValueError:
        raise ErreurAPI(f"Réponse non JSON reçue de {url}.")


@st.cache_data(ttl=300, show_spinner=False)
def charger_modules() -> list[dict]:
    """Liste des modules pour le menu déroulant (mise en cache 5 min)."""
    return appeler_api("GET", "/modules/")


@st.cache_data(ttl=300, show_spinner=False)
def charger_suite_complete(noms_modules: tuple[str, ...]) -> dict:
    """Nombre et durée totale de TOUS les tests de la suite.

    L'API n'expose pas cette valeur sans enregistrer de rapport (POST /rapport/).
    Comme chaque test couvre au moins un module, l'union des tests impactés par
    chaque module donne la suite complète : on additionne leurs durées sans doublon.
    """
    durees: dict[str, float] = {}
    for nom in noms_modules:
        for test in appeler_api("POST", "/impact/", {"module_modifie": nom})["tests"]:
            durees[test["test_id"]] = test["duree_sec"]
    return {"nb_tests": len(durees), "duree_sec": sum(durees.values())}


@st.cache_data(ttl=60, show_spinner=False)
def charger_risque() -> list[dict]:
    """Score de risque par module (mise en cache 1 min)."""
    return appeler_api("GET", "/risque/")


# ---------------------------------------------------------------------------
# Fonctions de présentation
# ---------------------------------------------------------------------------
def formater_duree(secondes: float) -> str:
    """Formate une durée en « 1 h 05 min », « 12 min 30 s » ou « 45 s »."""
    secondes = int(round(secondes))
    heures, reste = divmod(secondes, 3600)
    minutes, sec = divmod(reste, 60)
    if heures:
        return f"{heures} h {minutes:02d} min"
    if minutes:
        return f"{minutes} min {sec:02d} s"
    return f"{sec} s"


def couleur_ligne(test: dict) -> str:
    """Choisit la couleur d'une ligne du tableau.

    Si l'API fournit la sévérité des bugs (champ « severite_max » ou « severites »),
    elle est utilisée directement. Sinon on se rabat sur le nombre de bugs détectés,
    seule information disponible dans la réponse actuelle de POST /impact/.
    """
    severites = test.get("severites") or ([test["severite_max"]] if test.get("severite_max") else [])
    for severite in ("Bloquante", "Majeure", "Mineure"):
        if severite in severites:
            return COULEUR_PAR_SEVERITE[severite]
    nb_bugs = test.get("nb_bugs", 0)
    if nb_bugs >= 3:
        return "rouge"
    if nb_bugs == 2:
        return "orange"
    if nb_bugs == 1:
        return "vert"
    return ""


def severite_disponible(tests: list[dict]) -> bool:
    """Indique si la réponse de l'API contient la sévérité des bugs."""
    return any("severites" in t or "severite_max" in t for t in tests)


def expliquer_chemin(test: dict, module_modifie: str) -> str:
    """Phrase expliquant pourquoi un test est sélectionné."""
    chemin = test["chemin_impact"]
    if test["niveau_impact"] == 0 or len(chemin) < 2:
        return f"couvre directement **{module_modifie}** (modifié)"
    maillons = [f"**{chemin[0]}** dépend de **{chemin[1]}**"]
    maillons += [f"qui dépend de **{m}**" for m in chemin[2:]]
    return ", ".join(maillons) + " (modifié)"


# ---------------------------------------------------------------------------
# Barre latérale : choix de la modification à simuler
# ---------------------------------------------------------------------------
st.sidebar.title("🔍 Test Impact Analysis")

try:
    modules = charger_modules()
except ErreurAPI as erreur:
    st.sidebar.error(f"❌ {erreur}")
    modules = []

noms_modules = [m["nom"] for m in modules]

with st.sidebar.form("simulation"):
    module_choisi = st.selectbox(
        "Module modifié",
        noms_modules,
        index=None,
        placeholder="Choisissez un module…" if noms_modules else "Aucun module disponible",
        disabled=not noms_modules,
    )
    auteur = st.text_input("Auteur", placeholder="ex. Samir")
    description = st.text_area("Description de la modification",
                               placeholder="ex. Refonte de la gestion des tokens JWT")
    simuler = st.form_submit_button("🔥 Simuler la modification", type="primary",
                                    width="stretch", disabled=not noms_modules)

if simuler:
    if not module_choisi:
        st.sidebar.warning("Choisissez d'abord un module.")
    else:
        try:
            with st.spinner(f"Analyse de l'impact d'une modification de {module_choisi}…"):
                impact = appeler_api("POST", "/impact/", {"module_modifie": module_choisi})
                suite = charger_suite_complete(tuple(noms_modules))
            # Conservé en session : le résultat survit aux re-exécutions du script
            # (ex. clic sur le bouton de rapport)
            st.session_state["resultat_simulation"] = {
                "impact": impact,
                "suite": suite,
                "auteur": auteur.strip(),
                "description": description.strip(),
                "date": datetime.now().isoformat(timespec="seconds"),
            }
            st.session_state.pop("rapport", None)
        except ErreurAPI as erreur:
            st.sidebar.error(f"❌ {erreur}")

st.sidebar.caption(f"API : {API_URL}")


# ---------------------------------------------------------------------------
# Page principale : deux onglets
# ---------------------------------------------------------------------------
onglet_impact, onglet_risque = st.tabs(["📊 Analyse d'impact", "⚠️ Top modules à risque"])

# ----------------------------- Onglet 1 -----------------------------------
with onglet_impact:
    simulation = st.session_state.get("resultat_simulation")

    if not simulation:
        st.header("Analyse d'impact")
        st.info("👈 Choisissez un module dans la barre latérale puis cliquez sur "
                "**🔥 Simuler la modification**.")
    else:
        impact = simulation["impact"]
        suite = simulation["suite"]
        tests = impact["tests"]
        module_modifie = impact["module_modifie"]

        st.header(f"Impact d'une modification de « {module_modifie} »")
        if simulation["auteur"] or simulation["description"]:
            st.caption(" — ".join(filter(None, [
                f"Auteur : {simulation['auteur']}" if simulation["auteur"] else "",
                simulation["description"],
            ])))

        # --- Métriques
        duree_impactee = sum(t["duree_sec"] for t in tests)
        duree_totale = suite["duree_sec"]
        economie = duree_totale - duree_impactee
        pourcentage = 100 * economie / duree_totale if duree_totale else 0.0

        col1, col2, col3, col4 = st.columns(4)
        col1.metric("Tests impactés", f"{len(tests)} / {suite['nb_tests']}")
        col2.metric("Temps estimé (impactés)", formater_duree(duree_impactee))
        col3.metric("Temps total de la suite", formater_duree(duree_totale))
        # Le delta positif s'affiche en vert : on y met le temps gagné
        col4.metric("Économie de temps", f"{pourcentage:.1f} %",
                    delta=f"{formater_duree(economie)} gagnées", delta_color="normal")

        if not tests:
            st.success("Aucun test n'est impacté par cette modification.")
        else:
            # --- Tableau des tests impactés, trié par priorité décroissante
            st.subheader("🧪 Tests impactés")
            df = pd.DataFrame(tests).sort_values(
                ["priorite", "niveau_impact", "test_id"], ascending=[False, True, True]
            )
            couleurs = df.apply(couleur_ligne, axis=1).tolist()
            df_affiche = df[["test_id", "nom", "type", "module_concerne",
                             "niveau_impact", "priorite"]].rename(
                columns={"module_concerne": "module"}).reset_index(drop=True)

            style = df_affiche.style.apply(
                lambda ligne: [COULEURS.get(couleurs[ligne.name], "")] * len(ligne), axis=1
            )
            st.dataframe(style, width="stretch", hide_index=True, height=420)

            if severite_disponible(tests):
                st.caption("🟥 Bloquante · 🟧 Majeure · 🟩 Mineure — sévérité la plus haute "
                           "parmi les bugs détectés par le test · sans couleur : aucun bug")
            else:
                st.caption("🟥 3 bugs ou plus · 🟧 2 bugs · 🟩 1 bug · sans couleur : aucun bug — "
                           "l'API ne renvoie pas encore la sévérité des bugs, la couleur "
                           "reflète donc le nombre de bugs détectés par le test.")

            # --- Comparaison des durées (en minutes)
            st.subheader("⏱️ Temps d'exécution")
            st.bar_chart(
                pd.DataFrame(
                    {"Durée (min)": [duree_totale / 60, duree_impactee / 60]},
                    index=["Suite complète", "Tests impactés"],
                ),
                y_label="Durée (min)",
                horizontal=True,
            )

            # --- Chemins d'impact : un volet par module impacté
            st.subheader("🛤️ Chemin d'impact")
            st.caption("Pourquoi chaque test est sélectionné, regroupé par module couvert.")
            for module in impact["modules_impactes"]:
                tests_module = [t for t in tests if t["module_concerne"] == module]
                niveau = tests_module[0]["niveau_impact"]
                titre = (f"{module} — {len(tests_module)} test(s) · "
                         + ("direct" if niveau == 0 else f"niveau {niveau}"))
                with st.expander(titre, expanded=(niveau == 0)):
                    st.markdown(f"Chemin : `{' → '.join(tests_module[0]['chemin_impact'])}`")
                    for t in sorted(tests_module, key=lambda x: (-x["priorite"], x["test_id"])):
                        st.markdown(f"- `{t['test_id']}` {t['nom']} → car "
                                    f"{expliquer_chemin(t, module_modifie)}")

        # --- Rapport (enregistré dans MongoDB par l'API)
        st.divider()
        st.subheader("📄 Rapport")
        if st.button("📥 Générer rapport PDF/JSON"):
            try:
                with st.spinner("Génération du rapport…"):
                    # L'API enregistre l'auteur et la description : nœud Modification
                    # dans Neo4j et champs du rapport dans MongoDB
                    st.session_state["rapport"] = appeler_api("POST", "/rapport/", {
                        "module_modifie": module_modifie,
                        "auteur": simulation["auteur"],
                        "description": simulation["description"],
                    })
            except ErreurAPI as erreur:
                st.error(f"❌ {erreur}")

        rapport = st.session_state.get("rapport")
        if rapport:
            st.success(f"✅ Rapport enregistré dans MongoDB (id `{rapport['_id']}`) et "
                       f"modification `{rapport['modification_id']}` enregistrée dans Neo4j — "
                       f"{rapport['nb_tests_impactes']} tests à exécuter, "
                       f"{rapport['economie_pourcent']} % de temps économisé.")
            st.download_button(
                "💾 Télécharger le rapport JSON",
                data=json.dumps(rapport, ensure_ascii=False, indent=2),
                file_name=f"rapport_tia_{module_modifie}_{rapport['_id']}.json",
                mime="application/json",
            )

# ----------------------------- Onglet 2 -----------------------------------
with onglet_risque:
    st.header("Top modules à risque")
    st.caption("Score = centralité de degré : nombre total de relations du module "
               "(dépendances, dépendants, tests, exigences). Plus il est élevé, plus "
               "une modification du module a un rayon d'impact large.")
    try:
        risque = charger_risque()
    except ErreurAPI as erreur:
        st.error(f"❌ {erreur}")
        risque = []

    if risque:
        df_risque = pd.DataFrame(risque)
        # L'API trie déjà par score décroissant ; sort=False conserve cet ordre
        st.bar_chart(df_risque, x="nom", y="score_centralite", x_label="Module",
                     y_label="Score de centralité", sort=False)
        st.dataframe(
            df_risque.rename(columns={
                "module_id": "id", "nom": "module", "score_centralite": "score",
                "nb_dependances": "dépendances", "nb_dependants": "dépendants",
                "nb_tests": "tests", "nb_exigences": "exigences", "nb_bugs": "bugs",
            }),
            width="stretch", hide_index=True,
        )
