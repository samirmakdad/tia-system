# 🔍 Test Impact Analysis (TIA)

Quand un module de code est modifié, quels tests faut-il relancer ?
**TIA** répond à cette question en modélisant une application e-commerce sous forme de
graphe (exigences, modules, tests, bugs) : il sélectionne uniquement les tests impactés
par une modification, directement ou via les dépendances entre modules, les classe par
risque et calcule le temps économisé par rapport à l'exécution de toute la suite.

- **Neo4j** stocke le graphe : `Exigence → Module → CasDeTest → Bug` et `Module -DEPEND_DE→ Module`.
- **MongoDB** stocke l'historique d'exécution des tests et les rapports générés.
- **FastAPI** expose l'analyse sous forme d'API REST.
- **Streamlit** fournit l'interface de simulation.

## Architecture

```
┌──────────────────────┐   HTTP/JSON   ┌──────────────────────┐   Bolt    ┌──────────────────────┐
│      Streamlit       │ ────────────► │       FastAPI        │ ────────► │        Neo4j         │
│ app/streamlit_app.py │               │     app/main.py      │           │  graphe des modules, │
│        :8501         │ ◄──────────── │        :8000         │           │   tests et bugs      │
└──────────────────────┘               └──────────┬───────────┘           │        :7687         │
                                                  │                       └──────────────────────┘
                                                  │ pymongo               ┌──────────────────────┐
                                                  └─────────────────────► │       MongoDB        │
                                                                          │ executions, rapports │
                                                                          │        :27017        │
                                                                          └──────────────────────┘
```

L'interface Streamlit n'accède jamais directement aux bases : elle passe uniquement par l'API.

### Modèle du graphe

```
(:Exigence)-[:IMPLEMENTEE_DANS]->(:Module)-[:COUVERT_PAR]->(:CasDeTest)-[:A_DETECTE]->(:Bug)
                                 (:Module)-[:DEPEND_DE]->(:Module)      // sans cycle
(:Modification {id, date, auteur, description})-[:TOUCHE]->(:Module)    // créé par POST /rapport/
```

### Structure du projet

```
tia-system/
├── app/
│   ├── main.py                 # API FastAPI
│   └── streamlit_app.py        # interface Streamlit
├── scripts/
│   ├── generer_donnees.py      # remplit Neo4j et MongoDB
│   └── queries_cypher.cypher   # requêtes Cypher clés, commentées
├── Dockerfile                  # image de l'API
├── docker-compose.yml          # Neo4j + MongoDB + API
└── requirements.txt
```

### Endpoints de l'API

| Méthode | Route                   | Rôle                                                             |
|---------|-------------------------|------------------------------------------------------------------|
| GET     | `/modules/`             | Liste des modules                                                |
| POST    | `/impact/`              | Tests impactés par la modification d'un module (jusqu'à 5 niveaux) |
| GET     | `/risque/`              | Score de risque (centralité) de chaque module                    |
| GET     | `/historique/{test_id}` | Dernières exécutions d'un test                                   |
| POST    | `/rapport/`             | Rapport d'économie de temps (MongoDB) + nœud `Modification` (Neo4j) |
| GET     | `/modifications/`       | Dernières modifications enregistrées, avec le module touché      |

Documentation interactive : <http://localhost:8000/docs>

## 1. Prérequis

- **Python 3.11+**
- **Neo4j 5** (accessible sur `neo4j://localhost:7687`, utilisateur `neo4j`, mot de passe `password123`)
- **MongoDB 7** (accessible sur `localhost:27017`)
- **ou** **Docker** avec Docker Compose, qui fournit Neo4j, MongoDB et l'API

## 2. Installation

```bash
python -m venv venv
# Windows (PowerShell)
.\venv\Scripts\Activate.ps1
# Linux / macOS
source venv/bin/activate

pip install -r requirements.txt
```

## 3. Lancement

### Étape 1 : générer les données

```bash
python scripts/generer_donnees.py          # idempotent : peut être relancé sans doublons
python scripts/generer_donnees.py --reset  # vide les bases avant de régénérer
```

### Étape 2 : lancer l'API

```bash
uvicorn app.main:app --reload
```

L'API est servie sur <http://localhost:8000> ; documentation sur <http://localhost:8000/docs>.

### Étape 3 : lancer l'interface Streamlit

```bash
streamlit run app/streamlit_app.py
```

L'interface est servie sur <http://localhost:8501>. Si l'API tourne ailleurs, définissez
`TIA_API_URL` (par exemple `TIA_API_URL=http://192.168.1.10:8000`).

### Alternative : Docker

> ⚠️ Arrêtez d'abord vos instances locales de Neo4j et MongoDB : les conteneurs utilisent
> les mêmes ports (7474, 7687, 27017).

```bash
docker compose up -d --build

# Les bases des conteneurs sont vides au premier démarrage : on les remplit depuis le conteneur de l'API
docker compose exec app python scripts/generer_donnees.py

# L'interface Streamlit reste lancée en local et pointe sur l'API du conteneur (port 8000)
streamlit run app/streamlit_app.py
```

Arrêt : `docker compose down` (ajoutez `-v` pour supprimer aussi les données).

### Variables d'environnement

| Variable         | Valeur par défaut           | Utilisée par               |
|------------------|-----------------------------|----------------------------|
| `NEO4J_URI`      | `neo4j://localhost:7687`    | API, générateur            |
| `NEO4J_USER`     | `neo4j`                     | API, générateur            |
| `NEO4J_PASSWORD` | `password123`               | API, générateur            |
| `MONGO_URI`      | `mongodb://localhost:27017` | API, générateur            |
| `MONGO_DB`       | `tia_db`                    | API, générateur            |
| `TIA_API_URL`    | `http://localhost:8000`     | Streamlit                  |

## 4. Captures d'écran

> _À compléter : déposer les images dans `docs/captures/`._

| Écran                                   | Capture                                                    |
|-----------------------------------------|------------------------------------------------------------|
| Analyse d'impact : métriques et tableau | ![Analyse d'impact](docs/captures/analyse_impact.png)      |
| Chemins d'impact                        | ![Chemins d'impact](docs/captures/chemins_impact.png)      |
| Top modules à risque                    | ![Modules à risque](docs/captures/modules_risque.png)      |
| Graphe dans Neo4j Browser               | ![Graphe Neo4j](docs/captures/graphe_neo4j.png)            |

## 5. Auteurs

- **Samir** — _à compléter_
- _Autres membres de l'équipe — à compléter_

📄 Rapport du projet : [lien vers le rapport](#) _(à compléter)_
