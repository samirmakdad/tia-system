# -*- coding: utf-8 -*-
"""
API FastAPI du projet « Test Impact Analysis » (TIA).

Sources de données (remplies par scripts/generer_donnees.py) :
  * Neo4j   : (:Exigence)-[:IMPLEMENTEE_DANS]->(:Module)-[:COUVERT_PAR]->(:CasDeTest)-[:A_DETECTE]->(:Bug)
              (:Module)-[:DEPEND_DE]->(:Module)   (graphe acyclique)
  * MongoDB : collection « executions » (historique), collection « rapports » (créée ici)

Lancement :
    uvicorn app.main:app --reload
Documentation interactive : http://127.0.0.1:8000/docs
"""

from __future__ import annotations

import os
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any
from uuid import uuid4

from fastapi import FastAPI, HTTPException, Path, Query
from neo4j import GraphDatabase
from neo4j.exceptions import Neo4jError, ServiceUnavailable
from pydantic import BaseModel, Field, field_validator
from pymongo import MongoClient
from pymongo.errors import PyMongoError

# ---------------------------------------------------------------------------
# Configuration (mêmes valeurs par défaut que le générateur de données)
# ---------------------------------------------------------------------------
NEO4J_URI = os.getenv("NEO4J_URI", "neo4j://localhost:7687")
NEO4J_USER = os.getenv("NEO4J_USER", "neo4j")
NEO4J_PASSWORD = os.getenv("NEO4J_PASSWORD", "password123")
NEO4J_DATABASE = os.getenv("NEO4J_DATABASE", "neo4j")

MONGO_URI = os.getenv("MONGO_URI", "mongodb://localhost:27017")
MONGO_DB = os.getenv("MONGO_DB", "tia_db")

PROFONDEUR_MAX = 5        # nombre maximal de sauts DEPEND_DE pris en compte
POIDS_BUG = 10            # priorité d'un test = nb bugs détectés × POIDS_BUG

# ---------------------------------------------------------------------------
# Requêtes Cypher (documentées dans scripts/queries_cypher.cypher)
# ---------------------------------------------------------------------------

# Vérifie l'existence d'un module (pour renvoyer un 404 propre)
CYPHER_MODULE_EXISTE = "MATCH (m:Module {nom: $nom}) RETURN m.id AS id LIMIT 1"

# Analyse d'impact : modules qui dépendent (directement ou transitivement, jusqu'à
# 5 niveaux) du module modifié, puis tests qui couvrent ces modules.
# Un même test peut être atteint par plusieurs chemins : on garde le plus court.
CYPHER_IMPACT = f"""
MATCH (modifie:Module {{nom: $nom}})
MATCH p = (impacte:Module)-[:DEPEND_DE*0..{PROFONDEUR_MAX}]->(modifie)
MATCH (impacte)-[:COUVERT_PAR]->(t:CasDeTest)
WITH t, impacte, p
ORDER BY length(p) ASC, impacte.nom ASC
WITH t, collect({{
        module: impacte.nom,
        niveau: length(p),
        chemin: [n IN nodes(p) | n.nom]
     }})[0] AS meilleur
OPTIONAL MATCH (t)-[:A_DETECTE]->(b:Bug)
WITH t, meilleur, count(DISTINCT b) AS nb_bugs
RETURN t.id            AS test_id,
       t.nom           AS nom,
       t.type          AS type,
       t.duree_sec     AS duree_sec,
       meilleur.module AS module_concerne,
       meilleur.niveau AS niveau_impact,
       meilleur.chemin AS chemin_impact,
       nb_bugs,
       nb_bugs * $poids_bug AS priorite
ORDER BY priorite DESC, niveau_impact ASC, test_id ASC
"""

# Score de risque par centralité de degré : nombre total de relations du module
# (toutes directions, tous types), avec le détail par type.
CYPHER_RISQUE = """
MATCH (m:Module)
RETURN m.id   AS module_id,
       m.nom  AS nom,
       COUNT { (m)-[:DEPEND_DE]->(:Module) }        AS nb_dependances,
       COUNT { (:Module)-[:DEPEND_DE]->(m) }        AS nb_dependants,
       COUNT { (m)-[:COUVERT_PAR]->(:CasDeTest) }   AS nb_tests,
       COUNT { (:Exigence)-[:IMPLEMENTEE_DANS]->(m) } AS nb_exigences,
       COUNT { (m)-[:COUVERT_PAR]->(:CasDeTest)-[:A_DETECTE]->(:Bug) } AS nb_bugs,
       COUNT { (m)--() }                            AS score_centralite
ORDER BY score_centralite DESC, nom ASC
"""

# Durée cumulée de la suite de tests complète
CYPHER_DUREE_TOTALE = """
MATCH (t:CasDeTest)
RETURN count(t) AS nb_tests, coalesce(sum(t.duree_sec), 0) AS duree_totale
"""

# Liste des modules (dropdown Streamlit)
CYPHER_MODULES = """
MATCH (m:Module)
RETURN m.id AS id, m.nom AS nom, m.langage AS langage,
       m.responsable AS responsable, m.nb_lignes AS nb_lignes
ORDER BY m.nom
"""

CYPHER_TEST_EXISTE = "MATCH (t:CasDeTest {id: $test_id}) RETURN t.nom AS nom LIMIT 1"

# Enregistre une modification de code (cahier des charges §6.1 / §6.2) :
# (:Modification {id, date, auteur, description})-[:TOUCHE]->(:Module)
# CREATE (et non MERGE) : chaque appel correspond à une nouvelle modification,
# l'identifiant est unique (contrainte modification_id créée par generer_donnees.py).
CYPHER_CREER_MODIFICATION = """
MATCH (m:Module {nom: $module})
CREATE (mo:Modification {id: $id, date: $date, auteur: $auteur, description: $description})
CREATE (mo)-[:TOUCHE]->(m)
RETURN mo.id AS id
"""

# Annulation (compensation) si le rapport n'a pas pu être enregistré dans MongoDB
CYPHER_SUPPRIMER_MODIFICATION = "MATCH (mo:Modification {id: $id}) DETACH DELETE mo"

# Dernières modifications, avec le module touché.
# toString() convertit le DateTime Neo4j en texte ISO 8601 sérialisable en JSON.
CYPHER_MODIFICATIONS = """
MATCH (mo:Modification)-[:TOUCHE]->(m:Module)
RETURN mo.id              AS id,
       toString(mo.date)  AS date,
       mo.auteur          AS auteur,
       mo.description     AS description,
       m.nom              AS module_touche
ORDER BY mo.date DESC
LIMIT $limite
"""


# ---------------------------------------------------------------------------
# Modèles Pydantic (validation des entrées / documentation des sorties)
# ---------------------------------------------------------------------------
class RequeteModule(BaseModel):
    """Corps des requêtes POST /impact/ et POST /rapport/."""
    module_modifie: str = Field(..., min_length=1, examples=["Authentification"])


class RequeteRapport(RequeteModule):
    """Corps de POST /rapport/ : module modifié + qui a modifié et pourquoi."""
    auteur: str | None = Field(None, max_length=100, examples=["Samir"])
    description: str | None = Field(None, max_length=2000,
                                    examples=["Refonte de la gestion des tokens JWT"])

    @field_validator("auteur", "description")
    @classmethod
    def vide_vers_none(cls, valeur: str | None) -> str | None:
        """Supprime les espaces ; une chaîne vide est enregistrée comme absente (null)."""
        if valeur is None:
            return None
        valeur = valeur.strip()
        return valeur or None


class ModificationSortie(BaseModel):
    id: str
    date: str
    auteur: str | None = None
    description: str | None = None
    module_touche: str


class TestImpacte(BaseModel):
    test_id: str
    nom: str
    type: str
    duree_sec: float
    module_concerne: str
    niveau_impact: int = Field(..., description="0 = test direct du module modifié")
    chemin_impact: list[str] = Field(..., description="Module couvert → … → module modifié")
    nb_bugs: int
    priorite: int = Field(..., description="nb bugs détectés × 10")


class ReponseImpact(BaseModel):
    module_modifie: str
    nb_tests_impactes: int
    modules_impactes: list[str]
    tests: list[TestImpacte]


class RisqueModule(BaseModel):
    module_id: str
    nom: str
    score_centralite: int
    nb_dependances: int
    nb_dependants: int
    nb_tests: int
    nb_exigences: int
    nb_bugs: int


class Module(BaseModel):
    id: str
    nom: str
    langage: str | None = None
    responsable: str | None = None
    nb_lignes: int | None = None


# ---------------------------------------------------------------------------
# Cycle de vie : ouverture / fermeture des connexions aux bases
# ---------------------------------------------------------------------------
@asynccontextmanager
async def cycle_de_vie(app: FastAPI):
    """Crée un seul driver Neo4j et un seul client MongoDB pour toute l'application."""
    app.state.neo4j = GraphDatabase.driver(NEO4J_URI, auth=(NEO4J_USER, NEO4J_PASSWORD))
    app.state.mongo = MongoClient(MONGO_URI, serverSelectionTimeoutMS=5000)
    try:
        yield
    finally:
        app.state.neo4j.close()
        app.state.mongo.close()


app = FastAPI(
    title="Test Impact Analysis API",
    description="Analyse de l'impact d'une modification de code sur les tests (Neo4j + MongoDB).",
    version="1.0.0",
    lifespan=cycle_de_vie,
)


# ---------------------------------------------------------------------------
# Fonctions utilitaires
# ---------------------------------------------------------------------------
def requete_neo4j(cypher: str, ecriture: bool = False, **params) -> list[dict[str, Any]]:
    """Exécute une requête Cypher et retourne une liste de dictionnaires.

    Par défaut en lecture ; ecriture=True pour les requêtes qui créent ou suppriment.
    Les erreurs de connexion sont traduites en 503 (service indisponible).
    """
    try:
        enregistrements, _, _ = app.state.neo4j.execute_query(
            cypher, params, database_=NEO4J_DATABASE, routing_="w" if ecriture else "r"
        )
    except ServiceUnavailable as erreur:
        raise HTTPException(status_code=503, detail=f"Neo4j indisponible : {erreur}")
    except Neo4jError as erreur:
        raise HTTPException(status_code=500, detail=f"Erreur Neo4j : {erreur.message}")
    return [e.data() for e in enregistrements]


def mongo_db():
    """Retourne la base MongoDB du projet."""
    return app.state.mongo[MONGO_DB]


def verifier_module(nom: str) -> None:
    """Lève une erreur 404 si le module n'existe pas dans le graphe."""
    if not requete_neo4j(CYPHER_MODULE_EXISTE, nom=nom):
        raise HTTPException(status_code=404, detail=f"Module introuvable : '{nom}'")


def analyser_impact(nom_module: str) -> list[dict[str, Any]]:
    """Retourne les tests impactés par la modification d'un module (404 si inconnu)."""
    nom_module = nom_module.strip()
    verifier_module(nom_module)
    return requete_neo4j(CYPHER_IMPACT, nom=nom_module, poids_bug=POIDS_BUG)


def modules_distincts(tests: list[dict[str, Any]]) -> list[str]:
    """Modules impactés (ordre : niveau d'impact puis nom)."""
    niveaux: dict[str, int] = {}
    for t in tests:
        m = t["module_concerne"]
        niveaux[m] = min(niveaux.get(m, t["niveau_impact"]), t["niveau_impact"])
    return sorted(niveaux, key=lambda m: (niveaux[m], m))


def serialiser_mongo(doc: dict[str, Any]) -> dict[str, Any]:
    """Rend un document MongoDB sérialisable en JSON (ObjectId → str, date → ISO 8601)."""
    resultat = {}
    for cle, valeur in doc.items():
        if cle == "_id":
            resultat[cle] = str(valeur)
        elif isinstance(valeur, datetime):
            # pymongo renvoie des dates naïves en UTC : on précise le fuseau
            if valeur.tzinfo is None:
                valeur = valeur.replace(tzinfo=timezone.utc)
            resultat[cle] = valeur.isoformat()
        else:
            resultat[cle] = valeur
    return resultat


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------
@app.get("/", tags=["Divers"])
def accueil():
    """Point d'entrée : rappel des endpoints disponibles."""
    return {
        "application": "Test Impact Analysis API",
        "documentation": "/docs",
        "endpoints": ["POST /impact/", "GET /risque/", "GET /historique/{test_id}",
                      "POST /rapport/", "GET /modifications/", "GET /modules/"],
    }


@app.post("/impact/", response_model=ReponseImpact, tags=["Analyse"])
def impact(requete: RequeteModule):
    """Tests impactés par la modification d'un module.

    Niveau 0 : tests qui couvrent directement le module modifié.
    Niveau n : tests d'un module qui dépend du module modifié via n relations DEPEND_DE
    (jusqu'à 5 niveaux). Tri : priorité décroissante, puis niveau croissant.
    """
    tests = analyser_impact(requete.module_modifie)
    return {
        "module_modifie": requete.module_modifie.strip(),
        "nb_tests_impactes": len(tests),
        "modules_impactes": modules_distincts(tests),
        "tests": tests,
    }


@app.get("/risque/", response_model=list[RisqueModule], tags=["Analyse"])
def risque():
    """Score de risque de chaque module = centralité de degré (nombre de relations).

    Un module très connecté (beaucoup de dépendants, de tests, d'exigences) a un
    impact plus large lorsqu'il est modifié. Résultat trié par score décroissant.
    """
    return requete_neo4j(CYPHER_RISQUE)


@app.get("/historique/{test_id}", tags=["Historique"])
def historique(
    test_id: str = Path(..., examples=["TC-0001"]),
    limite: int = Query(20, ge=1, le=500, description="Nombre d'exécutions à retourner"),
):
    """Dernières exécutions d'un cas de test (MongoDB), de la plus récente à la plus ancienne."""
    test = requete_neo4j(CYPHER_TEST_EXISTE, test_id=test_id)
    try:
        collection = mongo_db()["executions"]
        executions = list(collection.find({"test_id": test_id}).sort("date", -1).limit(limite))
        # Statistiques sur l'ensemble de l'historique du test (pas seulement la page)
        stats = list(collection.aggregate([
            {"$match": {"test_id": test_id}},
            {"$group": {
                "_id": None,
                "total": {"$sum": 1},
                "nb_fail": {"$sum": {"$cond": [{"$eq": ["$statut", "FAIL"]}, 1, 0]}},
                "duree_moyenne": {"$avg": "$duree_reelle"},
            }},
        ]))
    except PyMongoError as erreur:
        raise HTTPException(status_code=503, detail=f"MongoDB indisponible : {erreur}")

    if not test and not executions:
        raise HTTPException(status_code=404, detail=f"Cas de test introuvable : '{test_id}'")

    s = stats[0] if stats else {"total": 0, "nb_fail": 0, "duree_moyenne": None}
    return {
        "test_id": test_id,
        "nom": test[0]["nom"] if test else None,
        "nb_executions_total": s["total"],
        "taux_echec": round(s["nb_fail"] / s["total"], 3) if s["total"] else None,
        "duree_moyenne": round(s["duree_moyenne"], 2) if s["duree_moyenne"] is not None else None,
        "executions": [serialiser_mongo(e) for e in executions],
    }


@app.post("/rapport/", tags=["Analyse"])
def rapport(requete: RequeteRapport):
    """Rapport d'économie de temps pour une modification, sauvegardé dans MongoDB.

    Compare la durée de la suite complète à celle des seuls tests impactés.
    Enregistre aussi la modification dans Neo4j :
    (:Modification {id, date, auteur, description})-[:TOUCHE]->(:Module).
    Le document MongoDB du rapport référence ce nœud via « modification_id ».
    """
    module = requete.module_modifie.strip()
    tests = analyser_impact(module)          # 404 si le module n'existe pas
    total = requete_neo4j(CYPHER_DUREE_TOTALE)[0]

    # Identifiant lisible et unique : date + suffixe aléatoire
    maintenant = datetime.now(timezone.utc)
    modification_id = f"MODIF-{maintenant:%Y%m%d-%H%M%S}-{uuid4().hex[:6]}"

    duree_totale = float(total["duree_totale"])
    duree_impactee = float(sum(t["duree_sec"] for t in tests))
    economie = duree_totale - duree_impactee

    document = {
        "module_modifie": module,
        "modification_id": modification_id,
        "auteur": requete.auteur,
        "description": requete.description,
        "date": maintenant,
        "nb_tests_total": total["nb_tests"],
        "nb_tests_impactes": len(tests),
        "nb_tests_evites": total["nb_tests"] - len(tests),
        "duree_totale_sec": round(duree_totale, 2),
        "duree_impactee_sec": round(duree_impactee, 2),
        "economie_sec": round(economie, 2),
        "economie_pourcent": round(100 * economie / duree_totale, 2) if duree_totale else 0.0,
        "modules_impactes": modules_distincts(tests),
        "repartition_niveaux": {
            str(n): sum(1 for t in tests if t["niveau_impact"] == n)
            for n in sorted({t["niveau_impact"] for t in tests})
        },
        "tests_impactes": tests,
    }

    # 1) Neo4j : nœud Modification + relation TOUCHE vers le module modifié
    requete_neo4j(CYPHER_CREER_MODIFICATION, ecriture=True, id=modification_id,
                  date=maintenant, auteur=requete.auteur,
                  description=requete.description, module=module)

    # 2) MongoDB : le rapport. En cas d'échec, on supprime la modification créée
    #    à l'étape 1 pour ne pas laisser un nœud Neo4j sans rapport associé.
    try:
        resultat = mongo_db()["rapports"].insert_one(document)
    except PyMongoError as erreur:
        try:
            requete_neo4j(CYPHER_SUPPRIMER_MODIFICATION, ecriture=True, id=modification_id)
        except HTTPException:
            pass  # Neo4j aussi en échec : l'erreur MongoDB reste la plus utile à remonter
        raise HTTPException(status_code=503, detail=f"MongoDB indisponible : {erreur}")

    document["_id"] = resultat.inserted_id
    return serialiser_mongo(document)


@app.get("/modifications/", response_model=list[ModificationSortie], tags=["Historique"])
def modifications(
    limite: int = Query(20, ge=1, le=500, description="Nombre de modifications à retourner"),
):
    """Dernières modifications enregistrées (via POST /rapport/), de la plus récente
    à la plus ancienne, avec le module touché."""
    return requete_neo4j(CYPHER_MODIFICATIONS, limite=limite)


@app.get("/modules/", response_model=list[Module], tags=["Référentiel"])
def modules():
    """Liste de tous les modules (alimente le menu déroulant Streamlit)."""
    return requete_neo4j(CYPHER_MODULES)
