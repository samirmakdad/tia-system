// ===========================================================================
//  Test Impact Analysis — Requêtes Cypher clés
// ---------------------------------------------------------------------------
//  Modèle (rempli par scripts/generer_donnees.py) :
//    (:Exigence {id, titre, priorite})-[:IMPLEMENTEE_DANS]->(:Module)
//    (:Module {id, nom, langage, responsable, nb_lignes})-[:COUVERT_PAR]->(:CasDeTest)
//    (:CasDeTest {id, nom, type, duree_sec})-[:A_DETECTE]->(:Bug {id, titre, severite})
//    (:Module)-[:DEPEND_DE]->(:Module)          // graphe orienté sans cycle
//
//  Sens de DEPEND_DE : (Paiement)-[:DEPEND_DE]->(Authentification)
//  => si Authentification est modifié, Paiement est impacté.
//  On remonte donc les flèches DEPEND_DE *vers* le module modifié.
//
//  Utilisation dans Neo4j Browser (http://localhost:7474) :
//    :param nom => 'Authentification'
//  puis exécuter la requête voulue.
//  Ces requêtes sont reprises (en chaînes Python) dans app/main.py.
// ===========================================================================


// ---------------------------------------------------------------------------
// 1) ANALYSE D'IMPACT — chemin de longueur variable DEPEND_DE*0..5
// ---------------------------------------------------------------------------
//  * *0..5 : longueur 0 = le module modifié lui-même (tests directs),
//            longueur n = module qui dépend du module modifié via n sauts.
//  * Un test peut être atteint par plusieurs chemins (ex. Facturation dépend
//    de Paiement ET de Profil, tous deux dépendant d'Authentification) :
//    on trie par longueur puis on garde le premier élément => chemin le plus court.
//  * Le graphe étant acyclique, l'énumération des chemins est finie et la borne 5
//    protège contre une explosion combinatoire si le graphe grossit.
MATCH (modifie:Module {nom: $nom})
MATCH p = (impacte:Module)-[:DEPEND_DE*0..5]->(modifie)
MATCH (impacte)-[:COUVERT_PAR]->(t:CasDeTest)
WITH t, impacte, p
ORDER BY length(p) ASC, impacte.nom ASC
WITH t, collect({module: impacte.nom, niveau: length(p)})[0] AS meilleur
RETURN t.id            AS test_id,
       t.nom           AS nom,
       t.type          AS type,
       meilleur.module AS module_concerne,
       meilleur.niveau AS niveau_impact      // 0 = direct, 1, 2, ...
ORDER BY niveau_impact, test_id;


// ---------------------------------------------------------------------------
// 2) SCORE DE CENTRALITÉ — centralité de degré par module
// ---------------------------------------------------------------------------
//  * COUNT { (m)--() } compte toutes les relations du module, quel que soit
//    le sens ou le type (DEPEND_DE entrantes/sortantes, COUVERT_PAR,
//    IMPLEMENTEE_DANS). Plus un module est connecté, plus sa modification
//    est risquée.
//  * Le détail par type aide à interpréter le score (ex. beaucoup de
//    dépendants = fort rayon d'impact).
//  * Syntaxe COUNT { } : Neo4j 5+.
MATCH (m:Module)
RETURN m.nom AS module,
       COUNT { (m)--() }                              AS score_centralite,
       COUNT { (:Module)-[:DEPEND_DE]->(m) }          AS nb_dependants,
       COUNT { (m)-[:DEPEND_DE]->(:Module) }          AS nb_dependances,
       COUNT { (m)-[:COUVERT_PAR]->(:CasDeTest) }     AS nb_tests,
       COUNT { (:Exigence)-[:IMPLEMENTEE_DANS]->(m) } AS nb_exigences
ORDER BY score_centralite DESC, module;


// ---------------------------------------------------------------------------
// 3) PRIORISATION RISK-BASED — tests impactés classés par historique de bugs
// ---------------------------------------------------------------------------
//  * priorite = nombre de bugs déjà détectés par le test × 10 : un test qui a
//    souvent trouvé des bugs a plus de chances d'en trouver un nouveau.
//  * OPTIONAL MATCH : un test sans bug est conservé (priorite = 0).
//  * À priorité égale, on exécute d'abord les tests directs (niveau faible),
//    puis les plus rapides pour obtenir un retour au plus tôt.
MATCH (modifie:Module {nom: $nom})
MATCH p = (impacte:Module)-[:DEPEND_DE*0..5]->(modifie)
MATCH (impacte)-[:COUVERT_PAR]->(t:CasDeTest)
WITH t, min(length(p)) AS niveau_impact
OPTIONAL MATCH (t)-[:A_DETECTE]->(b:Bug)
WITH t, niveau_impact,
     count(DISTINCT b)                         AS nb_bugs,
     collect(DISTINCT b.severite)              AS severites
RETURN t.id        AS test_id,
       t.nom       AS nom,
       t.type      AS type,
       t.duree_sec AS duree_sec,
       niveau_impact,
       nb_bugs,
       severites,
       nb_bugs * 10 AS priorite
ORDER BY priorite DESC, niveau_impact ASC, duree_sec ASC;


// ---------------------------------------------------------------------------
// 4) CHEMIN D'IMPACT — modules traversés entre le module impacté et le modifié
// ---------------------------------------------------------------------------
//  * nodes(p) renvoie la liste des nœuds du chemin ; la compréhension de liste
//    [n IN nodes(p) | n.nom] la transforme en liste de noms lisible,
//    ex. ["Facturation", "Paiement", "Authentification"].
//  * Le premier élément est le module impacté, le dernier le module modifié.
//  * Tous les chemins sont listés (un module peut être atteint de plusieurs façons).
MATCH (modifie:Module {nom: $nom})
MATCH p = (impacte:Module)-[:DEPEND_DE*1..5]->(modifie)
RETURN impacte.nom                AS module_impacte,
       length(p)                  AS niveau_impact,
       [n IN nodes(p) | n.nom]    AS chemin_impact
ORDER BY niveau_impact, module_impacte;
