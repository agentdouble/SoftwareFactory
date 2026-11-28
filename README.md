# SoftwareFactory

SoftwareFactory est un framework Python et une CLI pour confier une demande à une équipe d’agents de développement. Un coordinateur Codex inspecte le dépôt, pose une question si nécessaire et produit un plan. Le contrôleur lance les agents et ouvre automatiquement une PR GitHub en brouillon pour chaque tâche qui produit un changement dans son périmètre. Les tests et la revue portent ensuite sur le résultat assemblé.

## Essayer le pilote

Dans le dépôt, lancer `sfactory`. Le formulaire sélectionne le projet et place le curseur dans **Nouvelle demande**. Écrire ou coller le texte, puis cliquer sur **Valider**. Au clavier, `Ctrl+S` envoie la demande et `Entrée` ajoute une ligne. Le suivi des agents s’ouvre dans le même terminal. Si le coordinateur pose une question, le même formulaire permet d’y répondre.

Le coordinateur inspecte les tests et choisit comment vérifier la demande. Depuis un autre dossier, indiquer le chemin du dépôt. Dans un script, l’appel sans sous-commande affiche l’aide et termine avec le code 0. Les commandes `run` et `submit --run` conservent leur sortie JSON et affichent la progression sur la sortie d’erreur quand celle-ci est un terminal.

Sur macOS ou Linux, utiliser Python 3.11+, Git et un Codex CLI authentifié qui prend en charge `exec --output-schema` et `sandbox -P :workspace`. La version testée sur Mac est 0.171.0. Le pilote utilise les modèles du compte Codex connecté.

```sh
uv tool install --editable .
demo=$(mktemp -d)
job=$(python3 examples/pilot.py "$demo/density" --project "density-$(basename "$demo")")
sfactory run "$job"
```

Le pilote initialise un petit dépôt Git, constate que son test échoue et soumet deux corrections indépendantes. Une fois la demande `verified`, le champ `candidate` contient le SHA testé. Le plan, les événements horodatés et le chemin des preuves sont disponibles avec `sfactory status "$job"`.

## Voir les agents en direct

Le terminal de `sfactory` affiche en direct le coordinateur, les workers, leur PID, leur durée et le vérificateur. Pour suivre une demande depuis un autre terminal, lancer `sfactory watch ID`. Sans identifiant, `sfactory watch` suit la demande active jusqu’à Ctrl+C.

Le tableau navigateur reste accessible avec `sfactory watch --web`, sur `127.0.0.1:8741`. Il présente les durées des agents sur une échelle commune et permet de consulter les tentatives précédentes. Utiliser le même `--home` ou `SFACTORY_HOME` que la demande.

Pour publier les PR de tâche, connecter `origin` au dépôt GitHub, y pousser la branche de départ et authentifier Git ainsi que `gh` avec les droits de publication. Le terminal affiche les liens et les erreurs de publication. `sfactory status ID` les conserve dans `task_prs`. Après avoir rétabli l’accès, `sfactory run ID` reprend les publications en attente, y compris pour une demande terminée. Une correction ultérieure de la même tâche met à jour sa branche et sa PR.

## Brancher un projet

```sh
sfactory init boutique --repo /chemin/vers/boutique
sfactory submit boutique "Conserver le filtre choisi après rechargement" --source support:184 --run
```

Par défaut, le coordinateur choisit les commandes pour chaque demande à partir des scripts, de la CI et des tests du dépôt. Si les tests existants ne couvrent pas le comportement, il prévoit un test ciblé ou une assertion exécutable. Le contrôleur enregistre les commandes du plan et les exécute dans un checkout propre du candidat avec le sandbox local de Codex. Les outils et dépendances doivent y être disponibles.

Pour imposer les vérifications d’un projet, ajouter par exemple `--check 'python3 -B tests/acceptance.py'` à `init`. L’option est répétable. `--protect` exclut un fichier ou un dossier des modifications planifiées. `--model` permet de choisir le modèle. `--disable-agent reviewer` désactive le vérificateur par défaut pour le projet (seul `reviewer` peut être désactivé ; relancer `init` sans cette option le réactive pour les nouvelles demandes). Sur une demande précise, `--disable-agent reviewer` ou `--enable-agent reviewer` sur `submit` surcharge ce réglage. Les checks continuent toujours de s’exécuter lorsque le vérificateur est désactivé. La configuration (y compris les agents désactivés) et le commit de base sont figés pour chaque demande lors de sa réception.

| Commande | Effet |
| --- | --- |
| `init PROJET --disable-agent reviewer` | Désactive le vérificateur par défaut pour les futures demandes du projet. Relancer `init` sans l’option le réactive ; les checks continuent de s’exécuter. |
| `submit PROJET TEXTE --source ID` | Met la demande en file. Rejouer le même identifiant et le même texte rend le même dossier. |
| `submit … --disable-agent reviewer` ou `--enable-agent reviewer` | Désactive ou réactive le vérificateur pour cette seule demande. La configuration est figée à la réception et les checks continuent de s’exécuter. |
| `submit … --case SIGNATURE` | Rattache deux sources à une même demande encore en file si le projet, la base, la configuration et la signature fournie coïncident. |
| `work --once` ou `work` | Traite la file une fois ou la surveille. Plusieurs processus peuvent consommer des demandes différentes. |
| `status` ou `status ID` | Retourne la file ou le dossier détaillé en JSON. |
| `answer ID "Précision"` | Joint une réponse à la question du coordinateur et remet la demande en file. |
| `run ID` | Exécute la demande ou reprend après une interruption dans le budget restant. |
| `import-orch PROJET TÂCHE --plan /chemin/orchestre.yaml` | Importe le titre, la demande et les critères d’une tâche existante dans un projet déjà enregistré. L’identifiant Orchestre sert de clé de rejeu. |
| `approve ID SHA` | Exporte le candidat vérifié dans le dépôt source sous `factory/ID`. Le SHA et la base locale sont contrôlés. |
| `pr ID` | Pousse la branche approuvée et ouvre une PR draft sur GitHub avec `gh`. Une nouvelle invocation retrouve la PR ou enregistre sa fusion si elle a eu lieu. |

Pickagent peut appeler `import-orch` puis `run` avec l’identifiant retourné ou laisser `work` consommer la file. Le branchement aux boards et la politique de fusion appartiennent à chaque projet.

## Ce que le contrôleur vérifie

Le plan contient les critères d’acceptation, les fichiers de chaque tâche et ses dépendances. Le contrôleur rejette les cycles, les chemins protégés et deux tâches indépendantes qui revendiquent le même fichier. Les tâches prêtes s’exécutent dans des worktrees distincts, avec la limite de parallélisme de la demande. Les tâches dépendantes voient les changements déjà intégrés.

Le contrôleur compare les fichiers réellement modifiés au périmètre annoncé et construit les commits dans un dépôt de travail isolé. Il lance les checks sur leur résultat combiné. Un agent de revue en lecture seule inspecte ensuite le candidat dans un autre checkout et rend un résultat motivé pour chaque critère. Un échec déclenche une tentative avec le diagnostic et le dernier candidat intégré, dans la limite du budget.

SQLite conserve les demandes et les événements. Un verrou par demande empêche deux contrôleurs de lancer la même exécution. Les sous-processus gérés conservent le verrou pendant leur vie. En cas d’arrêt brutal, la reprise conserve les traces et ouvre une nouvelle tentative à partir du dernier candidat enregistré, dans la limite des essais disponibles. Le temps écoulé depuis le départ d’une tentative interrompue est décompté à la reprise.

Les worktrees, sorties d’agents, logs des checks et rapports `review.json` restent disponibles sous `~/.local/state/softwarefactory/runs/<id>/`. Le rapport de revue relie le verdict au SHA. `SFACTORY_HOME` ou l’option globale `--home` change le répertoire d’état. Utiliser ce runtime pour des dépôts de confiance sur la machine de développement. Une fusion ou un déploiement relève du circuit GitHub du projet.

## Utiliser la bibliothèque

```python
from softwarefactory import Factory

factory = Factory()
factory.register("boutique", "/chemin/vers/boutique")
job = factory.submit("boutique", "Conserver le filtre après rechargement", source="support:184")
result = factory.run(job)
print(result["state"], result["candidate"], result["artifacts"])
```

Pour fournir un autre moteur d’agents, passer `Factory(agent=adaptateur)`. Le protocole `Agent.invoke` reçoit le rôle, le prompt, le checkout, le dossier de sortie, l’échéance monotone, le descripteur du verrou et le modèle. Le coordinateur renvoie un plan conforme à `PLAN`. Pour un projet en vérification automatique, son champ `checks` contient au moins une liste d’arguments, par exemple `[["python3", "-m", "unittest", "discover", "-s", "tests"]]`. Le worker modifie les fichiers attribués et le reviewer renvoie un verdict conforme à `REVIEW`. `factory.register(..., disabled_agents=['reviewer'])` désactive le vérificateur par défaut pour le projet (seul `'reviewer'` est optionnel), et `factory.submit(..., disable_agents=..., enable_agents=...)` surcharge ce réglage pour une demande donnée ; la configuration est figée à la réception et les checks restent toujours exécutés. Les vérifications et l’autorisation de publication restent dans le contrôleur.

## Vérifier le framework

```sh
uv run --locked python -m unittest discover -s tests -v
```

La suite utilise de vrais dépôts Git, des worktrees, SQLite, des sous-processus et le sandbox de checks. Les réponses des agents et l’API GitHub sont contrôlées dans les tests automatisés. Le pilote en début de document exécute les agents Codex réels. Les choix d’architecture et les sources de recherche figurent dans [le cadre de conception](FRAMEWORK.md).
