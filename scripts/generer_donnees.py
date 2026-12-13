#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Générateur de données pour le projet « Test Impact Analysis » (TIA).

Ce script remplit :
  * Neo4j   : le graphe Exigence -> Module -> CasDeTest -> Bug (+ dépendances entre modules)
  * MongoDB : la collection « executions » (historique d'exécution des tests)

Caractéristiques :
  * Données déterministes (graine aléatoire fixe) -> relancer le script produit
    exactement le même jeu de données.
  * Idempotent : MERGE côté Neo4j, upsert par _id côté MongoDB -> aucun doublon.
  * Dépendances entre modules vérifiées sans cycle (tri topologique de Kahn).
  * Insertion par lots (UNWIND / bulk_write) -> exécution en quelques secondes.

Utilisation :
    python scripts/generer_donnees.py            # génère / met à jour les données
    python scripts/generer_donnees.py --reset    # vide les bases avant de générer
"""

from __future__ import annotations

import argparse
import os
import random
import sys
import time
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone

from neo4j import GraphDatabase
from pymongo import MongoClient, ReplaceOne

# ---------------------------------------------------------------------------
# Configuration (surchargée possible via variables d'environnement)
# ---------------------------------------------------------------------------
NEO4J_URI = os.getenv("NEO4J_URI", "neo4j://localhost:7687")
NEO4J_USER = os.getenv("NEO4J_USER", "neo4j")
NEO4J_PASSWORD = os.getenv("NEO4J_PASSWORD", "password123")
NEO4J_DATABASE = os.getenv("NEO4J_DATABASE", "neo4j")

MONGO_URI = os.getenv("MONGO_URI", "mongodb://localhost:27017")
MONGO_DB = os.getenv("MONGO_DB", "tia_db")
MONGO_COLLECTION = "executions"

GRAINE = 42  # graine fixe -> données reproductibles d'une exécution à l'autre

# ---------------------------------------------------------------------------
# Référentiel métier : modules de l'application e-commerce
# ---------------------------------------------------------------------------
MODULES = [
    # (id, nom, langage, responsable)
    ("MOD-01", "Authentification", "Java", "Karim Benali"),
    ("MOD-02", "Panier", "Python", "Sophie Martin"),
    ("MOD-03", "Paiement", "Java", "Youssef El Amrani"),
    ("MOD-04", "Stock", "Go", "Claire Dubois"),
    ("MOD-05", "Livraison", "Python", "Mehdi Haddad"),
    ("MOD-06", "Recherche", "Python", "Lucas Bernard"),
    ("MOD-07", "Profil", "TypeScript", "Nadia Ouali"),
    ("MOD-08", "Notifications", "TypeScript", "Thomas Petit"),
    ("MOD-09", "Facturation", "Java", "Amina Chraibi"),
    ("MOD-10", "Catalogue", "Python", "Julien Moreau"),
]

# Dépendances réalistes : (module dépendant) -> (module dont il dépend)
DEPENDANCES = [
    ("Panier", "Stock"),
    ("Panier", "Catalogue"),
    ("Panier", "Authentification"),
    ("Paiement", "Authentification"),
    ("Paiement", "Panier"),
    ("Facturation", "Paiement"),
    ("Facturation", "Profil"),
    ("Facturation", "Notifications"),
    ("Livraison", "Stock"),
    ("Livraison", "Profil"),
    ("Livraison", "Notifications"),
    ("Stock", "Catalogue"),
    ("Recherche", "Catalogue"),
    ("Profil", "Authentification"),
    ("Notifications", "Profil"),
]

# 30 exigences : 3 par module. Chaque exigence peut aussi toucher un module secondaire.
EXIGENCES = [
    # (titre, module principal, module secondaire éventuel)
    ("Connexion par email et mot de passe", "Authentification", None),
    ("Authentification à deux facteurs", "Authentification", "Notifications"),
    ("Réinitialisation du mot de passe", "Authentification", "Notifications"),
    ("Ajout d'un article au panier", "Panier", "Catalogue"),
    ("Mise à jour des quantités du panier", "Panier", "Stock"),
    ("Persistance du panier entre sessions", "Panier", "Authentification"),
    ("Paiement par carte bancaire", "Paiement", None),
    ("Paiement en plusieurs fois", "Paiement", "Facturation"),
    ("Remboursement d'une commande", "Paiement", "Facturation"),
    ("Réservation du stock à la commande", "Stock", "Panier"),
    ("Alerte de rupture de stock", "Stock", "Notifications"),
    ("Synchronisation des stocks entrepôts", "Stock", None),
    ("Calcul des frais de livraison", "Livraison", "Panier"),
    ("Suivi de colis en temps réel", "Livraison", "Notifications"),
    ("Choix du point relais", "Livraison", None),
    ("Recherche plein texte des produits", "Recherche", "Catalogue"),
    ("Filtres et facettes de recherche", "Recherche", None),
    ("Suggestions automatiques de recherche", "Recherche", None),
    ("Modification des informations personnelles", "Profil", None),
    ("Gestion des adresses de livraison", "Profil", "Livraison"),
    ("Historique des commandes", "Profil", "Facturation"),
    ("Email de confirmation de commande", "Notifications", "Paiement"),
    ("Notifications push mobiles", "Notifications", None),
    ("Préférences de notification", "Notifications", "Profil"),
    ("Génération de facture PDF", "Facturation", None),
    ("Calcul de la TVA par pays", "Facturation", "Paiement"),
    ("Export comptable mensuel", "Facturation", None),
    ("Fiche produit détaillée", "Catalogue", None),
    ("Gestion des variantes produit", "Catalogue", "Stock"),
    ("Import massif du catalogue", "Catalogue", "Recherche"),
]

# Actions utilisées pour nommer les cas de test, par module
ACTIONS_TEST = {
    "Authentification": ["login_valide", "login_invalide", "token_expire", "2fa_code", "logout",
                         "reset_mdp", "verrouillage_compte", "session_concurrente"],
    "Panier": ["ajout_article", "suppression_article", "maj_quantite", "panier_vide",
               "fusion_panier", "code_promo", "persistance_session", "limite_quantite"],
    "Paiement": ["carte_valide", "carte_refusee", "3d_secure", "paiement_fractionne",
                 "remboursement", "timeout_banque", "double_debit", "devise_etrangere"],
    "Stock": ["reservation", "liberation", "rupture", "sync_entrepot", "inventaire",
              "seuil_alerte", "stock_negatif", "mouvement_concurrent"],
    "Livraison": ["calcul_frais", "point_relais", "suivi_colis", "adresse_invalide",
                  "livraison_express", "transporteur_indispo", "retour_colis", "zone_non_desservie"],
    "Recherche": ["plein_texte", "facettes", "autocompletion", "tri_prix", "pagination",
                  "faute_frappe", "resultat_vide", "indexation"],
    "Profil": ["maj_infos", "ajout_adresse", "suppression_compte", "historique_commandes",
               "changement_email", "rgpd_export", "photo_profil", "preferences"],
    "Notifications": ["email_confirmation", "push_mobile", "sms", "preferences_opt_out",
                      "template_rendu", "file_attente", "renvoi_echec", "desabonnement"],
    "Facturation": ["generation_pdf", "calcul_tva", "avoir", "export_comptable",
                    "numerotation", "facture_pro", "arrondis", "multi_devises"],
    "Catalogue": ["fiche_produit", "variantes", "import_csv", "prix_promo", "categories",
                  "images", "produit_desactive", "traduction"],
}

TYPES_TEST = ["Unitaire", "Integration", "E2E"]
POIDS_TYPES = [0.55, 0.30, 0.15]          # pyramide des tests
DUREES_PAR_TYPE = {                        # bornes de durée (secondes)
    "Unitaire": (0.05, 2.0),
    "Integration": (2.0, 30.0),
    "E2E": (30.0, 300.0),
}

SEVERITES = ["Bloquante", "Majeure", "Mineure"]
POIDS_SEVERITES = [0.15, 0.40, 0.45]

SYMPTOMES_BUG = [
    "NullPointerException lors de", "Timeout pendant", "Valeur incorrecte après",
    "Doublon créé lors de", "Message d'erreur absent pour", "Crash intermittent sur",
    "Mauvais arrondi dans", "Fuite mémoire pendant", "Condition de course sur",
    "Données non persistées après",
]


# ---------------------------------------------------------------------------
# Vérification d'acyclicité : tri topologique (algorithme de Kahn)
# ---------------------------------------------------------------------------
def tri_topologique(noeuds: list[str], aretes: list[tuple[str, str]]) -> list[str]:
    """Retourne un ordre topologique des modules.

    Lève une ValueError si le graphe de dépendances contient un cycle.
    Une arête (a, b) signifie « a dépend de b » : b doit apparaître avant a.
    """
    degre_entrant = {n: 0 for n in noeuds}
    successeurs = defaultdict(list)
    for dependant, dependance in aretes:
        if dependant not in degre_entrant or dependance not in degre_entrant:
            raise ValueError(f"Module inconnu dans la dépendance {dependant} -> {dependance}")
        if dependant == dependance:
            raise ValueError(f"Auto-dépendance interdite : {dependant}")
        successeurs[dependance].append(dependant)
        degre_entrant[dependant] += 1

    file = deque(sorted(n for n, d in degre_entrant.items() if d == 0))
    ordre = []
    while file:
        courant = file.popleft()
        ordre.append(courant)
        for suivant in successeurs[courant]:
            degre_entrant[suivant] -= 1
            if degre_entrant[suivant] == 0:
                file.append(suivant)

    if len(ordre) != len(noeuds):
        en_cycle = sorted(n for n, d in degre_entrant.items() if d > 0)
        raise ValueError(f"Cycle détecté dans les dépendances entre : {', '.join(en_cycle)}")
    return ordre


# ---------------------------------------------------------------------------
# Génération des données en mémoire
# ---------------------------------------------------------------------------
def generer_jeu_de_donnees(rng: random.Random) -> dict:
    """Construit l'ensemble des nœuds et relations (sans toucher aux bases)."""
    nom_vers_id = {nom: mid for mid, nom, _, _ in MODULES}

    # --- Dépendances : vérification d'absence de cycle avant toute écriture
    ordre = tri_topologique([m[1] for m in MODULES], DEPENDANCES)

    # --- Modules
    modules = [
        {"id": mid, "nom": nom, "langage": lang, "responsable": resp,
         "nb_lignes": rng.randint(2_000, 25_000)}
        for mid, nom, lang, resp in MODULES
    ]
    dependances = [
        {"source": nom_vers_id[a], "cible": nom_vers_id[b]} for a, b in DEPENDANCES
    ]
    # Index : module -> modules dont il dépend directement
    deps_directes = defaultdict(list)
    for a, b in DEPENDANCES:
        deps_directes[a].append(b)

    # --- Exigences (+ relation IMPLEMENTEE_DANS)
    exigences, rel_implementation = [], []
    for i, (titre, principal, secondaire) in enumerate(EXIGENCES, start=1):
        eid = f"EX-{i:03d}"
        priorite = rng.choices(["Haute", "Moyenne", "Basse"], weights=[0.35, 0.45, 0.20])[0]
        exigences.append({"id": eid, "titre": titre, "priorite": priorite})
        rel_implementation.append({"exigence": eid, "module": nom_vers_id[principal]})
        if secondaire:
            rel_implementation.append({"exigence": eid, "module": nom_vers_id[secondaire]})

    # --- Cas de test (+ relation COUVERT_PAR)
    nb_tests = rng.randint(120, 200)
    noms_modules = [m[1] for m in MODULES]
    cas_de_test, rel_couverture = [], []
    modules_couverts_par_test = {}
    compteur_noms = defaultdict(int)

    for i in range(1, nb_tests + 1):
        tid = f"TC-{i:04d}"
        # Les premiers tests parcourent tous les modules pour garantir une couverture minimale
        principal = noms_modules[(i - 1) % len(noms_modules)] if i <= 30 else rng.choice(noms_modules)
        type_test = rng.choices(TYPES_TEST, weights=POIDS_TYPES)[0]
        dmin, dmax = DUREES_PAR_TYPE[type_test]
        duree = round(rng.uniform(dmin, dmax), 2)

        action = rng.choice(ACTIONS_TEST[principal])
        base_nom = f"test_{principal.lower()}_{action}"
        compteur_noms[base_nom] += 1
        nom = base_nom if compteur_noms[base_nom] == 1 else f"{base_nom}_{compteur_noms[base_nom]}"

        # Modules couverts : un test d'intégration / E2E traverse aussi des dépendances
        couverts = {principal}
        if type_test == "Integration" and deps_directes[principal]:
            couverts.add(rng.choice(deps_directes[principal]))
        elif type_test == "E2E":
            candidats = deps_directes[principal] or noms_modules
            couverts.update(rng.sample(candidats, k=min(len(candidats), rng.randint(1, 2))))

        cas_de_test.append({"id": tid, "nom": nom, "type": type_test, "duree_sec": duree})
        modules_couverts_par_test[tid] = couverts
        for m in sorted(couverts):
            rel_couverture.append({"module": nom_vers_id[m], "test": tid})

    # Index inverse : module -> tests qui le couvrent
    tests_par_module = defaultdict(list)
    for tid, mods in modules_couverts_par_test.items():
        for m in mods:
            tests_par_module[m].append(tid)

    # --- Bugs (+ relation A_DETECTE)
    nb_bugs = rng.randint(30, 50)
    bugs, rel_detection = [], []
    for i in range(1, nb_bugs + 1):
        bid = f"BUG-{i:03d}"
        module_bug = rng.choice(noms_modules)
        action = rng.choice(ACTIONS_TEST[module_bug]).replace("_", " ")
        titre = f"[{module_bug}] {rng.choice(SYMPTOMES_BUG)} {action}"
        severite = rng.choices(SEVERITES, weights=POIDS_SEVERITES)[0]
        bugs.append({"id": bid, "titre": titre, "severite": severite})
        # Le bug est détecté par 1 ou 2 tests couvrant le module concerné
        detecteurs = rng.sample(tests_par_module[module_bug],
                                k=min(len(tests_par_module[module_bug]), rng.randint(1, 2)))
        for tid in detecteurs:
            rel_detection.append({"test": tid, "bug": bid})

    return {
        "ordre_topologique": ordre,
        "modules": modules,
        "dependances": dependances,
        "exigences": exigences,
        "rel_implementation": rel_implementation,
        "cas_de_test": cas_de_test,
        "rel_couverture": rel_couverture,
        "bugs": bugs,
        "rel_detection": rel_detection,
    }


def generer_executions(rng: random.Random, cas_de_test: list[dict],
                       rel_detection: list[dict]) -> list[dict]:
    """Génère l'historique d'exécution des tests (documents MongoDB)."""
    tests_avec_bug = {r["test"] for r in rel_detection}
    nb_executions = rng.randint(600, 800)
    maintenant = datetime.now(timezone.utc).replace(microsecond=0)
    executions = []

    for i in range(1, nb_executions + 1):
        test = rng.choice(cas_de_test)
        # Un test ayant détecté des bugs échoue plus souvent
        proba_echec = 0.30 if test["id"] in tests_avec_bug else 0.05
        statut = "FAIL" if rng.random() < proba_echec else "PASS"
        duree_reelle = round(test["duree_sec"] * rng.uniform(0.8, 1.4), 2)
        date = maintenant - timedelta(days=rng.randint(0, 89),
                                      seconds=rng.randint(0, 86_399))
        build = f"build-{rng.randint(1000, 1999)}"

        logs = [
            f"[INFO] Démarrage de {test['nom']} ({test['type']}) sur {build}",
            f"[INFO] Environnement : {rng.choice(['ci-linux', 'ci-windows', 'staging'])}",
        ]
        if statut == "FAIL":
            logs.append(f"[ERROR] {rng.choice(['AssertionError: valeur attendue différente', 'TimeoutError: délai dépassé', 'ConnectionError: service indisponible', 'KeyError: champ manquant dans la réponse'])}")
        logs.append(f"[INFO] Fin du test : {statut} en {duree_reelle}s")

        executions.append({
            "_id": f"EXE-{i:05d}",   # identifiant stable -> upsert idempotent
            "test_id": test["id"],
            "date": date,
            "statut": statut,
            "duree_reelle": duree_reelle,
            "logs": "\n".join(logs),
        })
    return executions


# ---------------------------------------------------------------------------
# Écriture dans Neo4j
# ---------------------------------------------------------------------------
def ecrire_neo4j(driver, donnees: dict, reset: bool) -> dict:
    """Écrit le graphe dans Neo4j par lots (UNWIND + MERGE). Retourne les compteurs."""
    totaux = {"noeuds_crees": 0, "relations_creees": 0}

    def executer(requete: str, **params):
        resultat = driver.execute_query(requete, params, database_=NEO4J_DATABASE)
        compteurs = resultat.summary.counters
        totaux["noeuds_crees"] += compteurs.nodes_created
        totaux["relations_creees"] += compteurs.relationships_created

    if reset:
        driver.execute_query(
            "MATCH (n) WHERE n:Exigence OR n:Module OR n:CasDeTest OR n:Bug DETACH DELETE n",
            database_=NEO4J_DATABASE,
        )

    # Contraintes d'unicité : garantissent l'absence de doublons et accélèrent les MERGE.
    # « Modification » n'est pas générée ici : ses nœuds sont créés par l'API
    # (POST /rapport/), mais la contrainte doit exister avant la première création.
    for label in ("Exigence", "Module", "CasDeTest", "Bug", "Modification"):
        driver.execute_query(
            f"CREATE CONSTRAINT {label.lower()}_id IF NOT EXISTS "
            f"FOR (n:{label}) REQUIRE n.id IS UNIQUE",
            database_=NEO4J_DATABASE,
        )

    # --- Nœuds
    executer("""
        UNWIND $lignes AS l
        MERGE (m:Module {id: l.id})
        SET m.nom = l.nom, m.langage = l.langage,
            m.responsable = l.responsable, m.nb_lignes = l.nb_lignes
    """, lignes=donnees["modules"])

    executer("""
        UNWIND $lignes AS l
        MERGE (e:Exigence {id: l.id})
        SET e.titre = l.titre, e.priorite = l.priorite
    """, lignes=donnees["exigences"])

    executer("""
        UNWIND $lignes AS l
        MERGE (t:CasDeTest {id: l.id})
        SET t.nom = l.nom, t.type = l.type, t.duree_sec = l.duree_sec
    """, lignes=donnees["cas_de_test"])

    executer("""
        UNWIND $lignes AS l
        MERGE (b:Bug {id: l.id})
        SET b.titre = l.titre, b.severite = l.severite
    """, lignes=donnees["bugs"])

    # --- Relations
    executer("""
        UNWIND $lignes AS l
        MATCH (a:Module {id: l.source}), (b:Module {id: l.cible})
        MERGE (a)-[:DEPEND_DE]->(b)
    """, lignes=donnees["dependances"])

    executer("""
        UNWIND $lignes AS l
        MATCH (e:Exigence {id: l.exigence}), (m:Module {id: l.module})
        MERGE (e)-[:IMPLEMENTEE_DANS]->(m)
    """, lignes=donnees["rel_implementation"])

    executer("""
        UNWIND $lignes AS l
        MATCH (m:Module {id: l.module}), (t:CasDeTest {id: l.test})
        MERGE (m)-[:COUVERT_PAR]->(t)
    """, lignes=donnees["rel_couverture"])

    executer("""
        UNWIND $lignes AS l
        MATCH (t:CasDeTest {id: l.test}), (b:Bug {id: l.bug})
        MERGE (t)-[:A_DETECTE]->(b)
    """, lignes=donnees["rel_detection"])

    # Contrôle final côté base : aucun cycle DEPEND_DE ne doit exister
    enregistrements, _, _ = driver.execute_query(
        "MATCH p=(m:Module)-[:DEPEND_DE*1..]->(m) RETURN count(p) AS nb",
        database_=NEO4J_DATABASE,
    )
    if enregistrements[0]["nb"] > 0:
        raise RuntimeError("Cycle DEPEND_DE détecté dans Neo4j (données préexistantes ?). "
                           "Relancez avec --reset.")

    # Totaux présents en base (utile si le script est relancé : 0 création mais données présentes)
    enregistrements, _, _ = driver.execute_query("""
        CALL () { MATCH (n) WHERE n:Exigence OR n:Module OR n:CasDeTest OR n:Bug
                  RETURN count(n) AS noeuds }
        CALL () { MATCH ()-[r:IMPLEMENTEE_DANS|COUVERT_PAR|A_DETECTE|DEPEND_DE]->()
                  RETURN count(r) AS relations }
        RETURN noeuds, relations
    """, database_=NEO4J_DATABASE)
    totaux["noeuds_en_base"] = enregistrements[0]["noeuds"]
    totaux["relations_en_base"] = enregistrements[0]["relations"]
    return totaux


# ---------------------------------------------------------------------------
# Écriture dans MongoDB
# ---------------------------------------------------------------------------
def ecrire_mongodb(client: MongoClient, executions: list[dict], reset: bool) -> dict:
    """Insère / met à jour les exécutions (upsert par _id). Retourne les compteurs."""
    collection = client[MONGO_DB][MONGO_COLLECTION]
    if reset:
        collection.delete_many({})

    # Index utiles pour les futures analyses (historique d'un test, tri par date)
    collection.create_index([("test_id", 1), ("date", -1)])
    collection.create_index("statut")

    operations = [ReplaceOne({"_id": doc["_id"]}, doc, upsert=True) for doc in executions]
    resultat = collection.bulk_write(operations, ordered=False)
    return {
        "inserees": resultat.upserted_count,
        "mises_a_jour": resultat.modified_count,
        "en_base": collection.count_documents({}),
    }


# ---------------------------------------------------------------------------
# Point d'entrée
# ---------------------------------------------------------------------------
def main() -> int:
    parser = argparse.ArgumentParser(description="Génère les données du projet TIA.")
    parser.add_argument("--reset", action="store_true",
                        help="Supprime les données existantes avant génération.")
    args = parser.parse_args()

    debut = time.perf_counter()
    rng = random.Random(GRAINE)

    # 1) Génération en mémoire (inclut la vérification d'acyclicité)
    try:
        donnees = generer_jeu_de_donnees(rng)
    except ValueError as erreur:
        print(f"❌ Données invalides : {erreur}")
        return 1
    executions = generer_executions(rng, donnees["cas_de_test"], donnees["rel_detection"])

    # 2) Écriture Neo4j
    try:
        with GraphDatabase.driver(NEO4J_URI, auth=(NEO4J_USER, NEO4J_PASSWORD)) as driver:
            driver.verify_connectivity()
            stats_neo4j = ecrire_neo4j(driver, donnees, args.reset)
    except Exception as erreur:  # connexion refusée, authentification, etc.
        print(f"❌ Erreur Neo4j ({NEO4J_URI}) : {erreur}")
        return 1

    # 3) Écriture MongoDB
    try:
        client = MongoClient(MONGO_URI, serverSelectionTimeoutMS=5000)
        client.admin.command("ping")
        stats_mongo = ecrire_mongodb(client, executions, args.reset)
        client.close()
    except Exception as erreur:
        print(f"❌ Erreur MongoDB ({MONGO_URI}) : {erreur}")
        return 1

    duree = time.perf_counter() - debut

    # 4) Résumé
    nb_fail = sum(1 for e in executions if e["statut"] == "FAIL")
    print("=" * 60)
    print("  RÉSUMÉ DE LA GÉNÉRATION — Test Impact Analysis")
    print("=" * 60)
    print(f"  Modules       : {len(donnees['modules'])}")
    print(f"  Exigences     : {len(donnees['exigences'])}")
    print(f"  Cas de test   : {len(donnees['cas_de_test'])}")
    print(f"  Bugs          : {len(donnees['bugs'])}")
    print("-" * 60)
    print(f"  IMPLEMENTEE_DANS : {len(donnees['rel_implementation'])}")
    print(f"  COUVERT_PAR      : {len(donnees['rel_couverture'])}")
    print(f"  A_DETECTE        : {len(donnees['rel_detection'])}")
    print(f"  DEPEND_DE        : {len(donnees['dependances'])} (acyclique ✔)")
    print(f"  Ordre topologique : {' → '.join(donnees['ordre_topologique'])}")
    print("-" * 60)
    print(f"  Neo4j  — nœuds créés     : {stats_neo4j['noeuds_crees']}"
          f"  (total en base : {stats_neo4j['noeuds_en_base']})")
    print(f"  Neo4j  — relations créées : {stats_neo4j['relations_creees']}"
          f"  (total en base : {stats_neo4j['relations_en_base']})")
    print(f"  MongoDB — exécutions insérées : {stats_mongo['inserees']}"
          f", mises à jour : {stats_mongo['mises_a_jour']}"
          f"  (total en base : {stats_mongo['en_base']})")
    print(f"            dont FAIL : {nb_fail} / {len(executions)}")
    print("-" * 60)
    print(f"  Durée totale : {duree:.2f} s")
    print("=" * 60)
    return 0


if __name__ == "__main__":
    sys.exit(main())
