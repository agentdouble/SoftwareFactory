# SoftwareFactory

SoftwareFactory est un framework Python et une CLI pour confier une demande à une équipe d’agents de développement. Un coordinateur Codex, Claude Code ou Antigravity CLI (`agy`) inspecte le dépôt, pose une question si nécessaire et produit un plan. Le contrôleur lance les agents et ouvre automatiquement une PR GitHub en brouillon pour chaque tâche qui produit un changement dans son périmètre. Les tests et la revue portent ensuite sur le résultat assemblé.

## Essayer le pilote

Dans le dépôt, lancer `sf` (ou `sfactory`). Le terminal ouvre un espace fixe avec la conversation du coordinateur, les sorties d’agents et les réglages. Appuyer sur **Entrée** (ou `Ctrl+S`) pour envoyer un message et sur **Maj+Entrée** pour insérer un saut de ligne. Dans un terminal qui transmet les deux touches à l’identique, `Ctrl+J` insère un saut de ligne. Saisir **`/`** affiche directement le menu interactif des commandes (filtrable au clavier, navigable avec `↑`/`↓`, complétable avec `Tab`, validable avec `Entrée` ou au clic). L’accueil reprend une demande en cours du projet ou ouvre une nouvelle conversation. Une réponse à une question de clarification reprend la même demande. Une fois le travail lancé, on peut interroger le coordinateur sur son avancement. `/new` commence une autre demande et `/demandes` retrouve les précédentes. Les agents et les fusions déjà confirmées continuent en arrière-plan après la fermeture du terminal.

Saisir **`/settings`**, puis Entrée. Choisir le rôle à configurer (**Coordinateur**, **Builder**, **Reviewer**, **Chasseur de bugs**, **Idées**, **Mergeur**, **Débloqueur**, ou **Tous les rôles**), puis le moteur (**Codex**, **Claude Code** ou **Antigravity (agy)**), le **modèle** (modèle par défaut du moteur, modèle détecté ou identifiant personnalisé) et l’**effort de raisonnement** (`low` à `max`, plus `ultra` pour Codex). Le rôle **Coordinateur** couvre la planification et la conversation ; **Builder** couvre l’exécution des tâches (`worker`) ; **Reviewer** couvre la revue du candidat, la revue design et le diagnostic ; **Chasseur de bugs** couvre la passe `bug-hunter` et l’audit `/qa` (`qa-auditor`, avec repli sur **Reviewer** tant qu’il n’est pas personnalisé) ; **Idées** couvre la génération de propositions de tâches (`ideator`, avec repli sur **Coordinateur**) ; **Mergeur** couvre la revue avant fusion (`/merge-agent`, colonne `Merge` Mimpli) et la résolution de conflits Git sans force-push (`merge-reviewer` / `merge-resolver`, avec repli sur **Reviewer**) ; **Débloqueur** couvre le diagnostic des tâches bloquées/en échec et l’auto-correction isolée de SoftwareFactory (`unblocker` / `unblocker-fixer`, avec repli sur **Coordinateur**). Échap revient à l’étape précédente ; Ctrl+C annule sans enregistrer. Les mêmes réglages sont disponibles en ligne de commande avec `sfactory settings` (par exemple `sfactory settings --role unblocker --provider agy --effort high` ou `sfactory settings --list-models`). Les demandes et fusions déjà en file conservent leurs réglages figés. Le paramètre de projet `--model` reste utilisé en secours pour les rôles sans modèle explicite qui utilisent le même moteur.

Pour un second abonnement Antigravity, lancer **`agy2`** une fois et s’y connecter avec l’autre compte, puis choisir le moteur **Antigravity 2 (agy2)** dans `/settings`. `agy2` exécute `agy` avec son propre `HOME` (`~/.agy2`, jeton stocké en fichier), mais ses conversations, l’historique et les résumés sont des liens vers `~/.gemini/antigravity-cli` : `--continue` et `--resume` retrouvent les mêmes conversations avec les deux comptes. À chaque lancement, `agy2` reprend les permissions d’`agy` (`permissions`, `toolPermission`, `allowNonWorkspaceAccess`) et ajoute ses dossiers de confiance aux siens ; son modèle reste propre.

Sur macOS ou Linux, installer Python 3.11+, Git et authentifier le CLI choisi. Codex utilise `exec --output-schema`. Claude Code utilise le mode restreint et les réponses structurées. Antigravity utilise `agy` en mode non interactif avec le schéma du rôle et le niveau d’effort choisi. Le coordinateur et les reviewers consultent les fichiers en lecture seule, et les workers Claude et agy disposent des outils d’édition dans leur checkout. Le contrôleur exécute les tests avec le sandbox de Codex s’il est installé. Une installation sans Codex utilise le programme `srt` du paquet npm `@anthropic-ai/sandbox-runtime`. [Référence Claude Code](https://code.claude.com/docs/en/cli-reference) · [Antigravity CLI](https://antigravity.google/docs/cli/headless/) · [Sandbox Runtime](https://github.com/anthropics/sandbox-runtime)

Depuis un autre dossier, indiquer le chemin du dépôt. Dans un script, l’appel sans sous-commande affiche l’aide. Les commandes `run` et `submit --run` conservent leur sortie JSON et affichent la progression sur la sortie d’erreur quand celle-ci est un terminal.

```sh
uv tool install --editable .
demo=$(mktemp -d)
job=$(python3 examples/pilot.py "$demo/density" --project "density-$(basename "$demo")")
sfactory run "$job"
```

Le pilote initialise un petit dépôt Git, constate que son test échoue et soumet deux corrections indépendantes. Une fois la demande `verified`, le champ `candidate` contient le SHA testé. Le plan, les événements horodatés et le chemin des preuves sont disponibles avec `sfactory status "$job"`.

## Voir les agents en direct

Une ligne animée sous les onglets indique l’activité du projet, par exemple le plan du coordinateur, les tâches des agents ou les tests en cours. Si plusieurs tâches dépassent la largeur du terminal, elles s’affichent à tour de rôle. La ligne disparaît au repos. `/agents` ouvre les sorties individuelles. Le suivi détaillé avec les PID et les durées reste disponible dans `sfactory watch`. Pour suivre une demande depuis un autre terminal, lancer `sfactory watch ID`. Sans identifiant, `sfactory watch` suit la demande active jusqu’à Ctrl+C.

Le tableau navigateur reste accessible avec `sfactory watch --web`, sur `127.0.0.1:8741`. Il présente les durées des agents sur une échelle commune et permet de consulter les tentatives précédentes. Utiliser le même `--home` ou `SFACTORY_HOME` que la demande.

Pour publier les PR de tâche, connecter `origin` au dépôt GitHub et authentifier Git et `gh` avec les droits de publication. Le terminal affiche les liens et les erreurs de publication. `sfactory status ID` les conserve dans `task_prs`. Après avoir rétabli l’accès, `sfactory run ID` reprend les publications en attente, y compris pour une demande terminée. Une correction ultérieure de la même tâche met à jour sa branche et sa PR.

## Confier une fusion à l’agent

Pour fusionner une ou plusieurs PR ciblant `dev` avec revue agent, saisir par exemple `/merge-agent 12 15` dans la conversation. La confirmation affiche les PR sélectionnées et leurs révisions dans l’ordre choisi (un brouillon est automatiquement publié au moment de la fusion). Les choix confirmés forment une file persistante par dépôt. Chaque fusion repart de la base courante et utilise la tête confirmée. Les PR suivies par SoftwareFactory passent leurs preuves de fusion quand elles en ont. Le Reviewer configuré dans `/settings` examine un checkout isolé du résultat combiné et le contrôleur exécute les commandes de vérification avant de demander la fusion à GitHub. La PR conserve les règles de sa branche. Une tête remplacée, un conflit, un contrôle en échec ou une objection en revue laisse la PR **à revoir**. Les autres PR gardent leur place et sont examinées à leur tour ; les journaux de revue restent visibles dans `/agents`.

## Brancher un projet

```sh
sfactory init boutique --repo /chemin/vers/boutique
sfactory submit boutique "Conserver le filtre choisi après rechargement" --source support:184 --run
```

À l’inscription du projet ou à sa prochaine demande, `sfactory` prépare les branches `dev` et `prod` et crée celles qui manquent sur `origin` s’il est configuré. Pour un dépôt neuf, elles démarrent au commit initial. Chaque nouvelle demande part du commit de `dev` sur `origin`, ou de `dev` local pour un dépôt sans distant. Toutes les PR ciblent directement `dev`. Une PR dépendante inclut les changements de ses prérequis et indique leur ordre de fusion. La promotion de `dev` vers `prod` est une décision humaine. Les demandes déjà enregistrées gardent leur base historique.

Par défaut, le coordinateur choisit les commandes pour chaque demande à partir des scripts, de la CI et des tests du dépôt. Si les tests existants ne couvrent pas le comportement, il prévoit un test ciblé ou une assertion exécutable. Le contrôleur enregistre les commandes du plan et les exécute dans un checkout propre du candidat dans le sandbox local. Les outils et dépendances doivent y être disponibles.

Pour imposer les vérifications d’un projet, ajouter par exemple `--check 'python3 -B tests/acceptance.py'` à `init`. L’option est répétable. `--protect` exclut un fichier ou un dossier des modifications planifiées. `--model` permet de choisir le modèle. La configuration et le commit de base sont figés pour chaque demande lors de sa réception.

| Commande | Effet |
| --- | --- |
| `settings [--role RÔLE] [--provider MOTEUR] [--model MODÈLE] [--effort NIVEAU]` | Consulte ou règle le moteur, le modèle spécifique et l’effort pour `coordinator`, `worker`, `reviewer`, `bug-hunter` ou `all` (`--default-model` rétablit le défaut, `--list-models` liste les modèles détectés). |
| `submit PROJET TEXTE --source ID` | Met la demande en file. Rejouer le même identifiant et le même texte rend le même dossier. |
| `submit … --case SIGNATURE` | Rattache deux sources à une même demande encore en file si le projet, la base, la configuration et la signature fournie coïncident. |
| `work --once` ou `work` | Traite la file une fois ou la surveille. Plusieurs processus peuvent consommer des demandes différentes. |
| `memory PROJET` | Liste les parcours vérifiés du projet, leurs étapes, leur commande et la première et la dernière preuve. |
| `status` ou `status ID` | Retourne la file ou le dossier détaillé en JSON. |
| `answer ID "Précision"` | Joint une réponse à la question du coordinateur et remet la demande en file. |
| `run ID [--resume]` | Exécute la demande ou reprend après une interruption (`--resume` reprend aussi une demande en échec). |
| `resume ID [--feedback TEXTE]` | Reprend une demande en échec en re-vérifiant le candidat existant (ou relance les workers si `--feedback` est fourni). |
| `revise CIBLE TEXTE [--project PROJET] [--no-run]` | Demande une modification sur une demande ou une PR (`#12` ou `ID`) en mettant à jour la même PR. |
| `import-orch PROJET TÂCHE --plan /chemin/orchestre.yaml` | Importe le titre, la demande et les critères d’une tâche existante dans un projet déjà enregistré. L’identifiant Orchestre sert de clé de rejeu. |
| `verify-pr ID [--task TÂCHE]` | Rejoue les vérifications sur la version de fusion que GitHub prépare actuellement. Retourne un code d’échec si une PR est en échec ou si la vérification reste sans conclusion. |
| `approve ID SHA` | Exporte le candidat vérifié dans le dépôt source sous `factory/ID`. Le SHA et la base locale sont contrôlés. |
| `pr ID` | Pousse la branche approuvée et ouvre une PR draft sur GitHub avec `gh`. Une nouvelle invocation retrouve la PR ou enregistre sa fusion si elle a eu lieu. |
| `kanban install [--file CHEMIN] [--max-parallel N]` | Active la synchro bidirectionnelle avec le Kanban intégré de Mimpli et installe le LaunchAgent macOS (`WatchPaths`). |
| `kanban status` / `kanban sync` / `kanban watch` | Consulte l’état du pont Kanban, exécute un passage ou surveille `kanban.json` au premier plan. |
| `kanban uninstall` | Retire le LaunchAgent et désactive la synchro (`--keep-sync` conserve la synchro `sf → Kanban`). |
| `ideas policy PROJET [--on\|--off] [--max N] [--guidance TEXTE]` | Active ou désactive l’agent Idées pour un projet, fixe le plafond d’idées en attente (4 par défaut) et le principe libre à suivre (aussi accessible via `/ideas` dans le terminal). |
| `ideas run PROJET [--count N] [--force]` / `ideas list [PROJET]` | Génère immédiatement des propositions dans la colonne `Idées agent` de Mimpli (en excluant les cartes `Idées refusées`) ou consulte l’historique. |
| `unblock policy [--on\|--off] [--auto-fix-sf on\|off] [--max-attempts N]` | Active ou règle l’agent **Débloqueur** (aussi accessible via `/unblock` dans le terminal) : diagnostic auto sur échec, interruption ou `Merge` bloqué, auto-correction SF en worktree isolé + tests avant application, et plafond anti-boucle. |
| `unblock run [JOB_ID] [--force]` / `unblock list [JOB_ID]` / `unblock show RUN_ID` | Diagnostique et débloque immédiatement une tâche (ou la prochaine bloquée), ou consulte l’historique et le rapport complet d’une intervention. |
| `pause [PROJET] [--all] [--reason TEXTE] [--no-stop]` / `unpause [PROJET] [--all]` | Met en pause un projet ou toute la factory (stoppe les exécutions actives en conservant leur budget de tentatives, bloque lancements, merges, idées et débloqueur), ou reprend et relance la file (aussi via `/pause` dans le terminal). |
| `allocation [--tasks N] [--per-project N] [--workers N] [--unblockers N]` | Consulte ou règle le nombre d’agents alloués en parallèle (tâches globales, plafond par projet, workers par tâche et débloqueurs simultanés ; aussi accessible via `/allocation` ou `/settings` dans le terminal). |
| `qa run PROJET [--rev REF] [--static-only] [--create-jobs] [--create-kanban] [--create-issues]` | Lance un audit QA proactif sur `dev` (checks, mémoire de régression, santé web + exploration interactive, agent `qa-auditor` avec exécution sandbox des reproductions). |
| `qa list [PROJET]` / `qa show RUN_ID` | Consulte l’historique et le rapport détaillé des campagnes QA. |
| `qa policy PROJET [--bug-hunt on\|off] [--web-health on\|off]` | Active ou désactive la passe dédiée `bug-hunter` et la santé runtime web sur un projet. |
| `bug report PROJET TITRE [--observed …] [--expected …] [--repro CMD] [--guardrail …] [--run]` | Enregistre un bug (échappé par défaut), vérifie sa reproduction sur `dev`, mémorise le garde-fou et ouvre la demande de correction (baseline rouge→vert + test durable). |
| `bug list [PROJET] [--status open\|fixing\|fixed\|wontfix\|all]` | Liste les bugs suivis (attrapés par SF et échappés). |
| `bug resolve BUG_ID [--guardrail …]` | Clôt un bug et associe un garde-fou réinjecté dans les demandes futures. |
| `metrics [PROJET]` / `bug metrics [PROJET]` | Mesure le taux de détection de bugs (SF vs humain), le taux d’`inconclusive`, les régressions, les parcours mémoire et la consommation agrégée de tokens/coûts par rôle et moteur (également exposée dans `sf status ID`). |

## Culture du test et détection de bugs

SoftwareFactory combine cinq couches complémentaires pour détecter les bugs avant et après fusion :

1. **Environnement sandbox unifié (`sandbox_env.py`)** : chaque `check` et chaque preuve isolée dispose de caches locaux inscriptibles (`CLANG_MODULE_CACHE_PATH`, `SWIFTPM_MODULECACHE_OVERRIDE`, `SWIFT_PACKAGE_CACHE_PATH`, `XDG_CACHE_HOME`), normalise `swift test/build/run` avec `--disable-sandbox` dans le sandbox, et relie en lecture seule `node_modules` depuis le dépôt enregistré uniquement quand le lockfile correspond octet par octet (nettoyé avant le contrôle d’intégrité Git).
2. **Santé runtime web automatique (`web_health.py` & `design/browser.py`)** : dès qu’un candidat touche au frontend (y compris sans `sf design configure`), Chromium vérifie à 390 et 1 440 px l’absence d’exception JS (`pageerror`), de `console.error`, d’erreur HTTP 4xx/5xx, de requête échouée, d’image cassée, de page vide et de débordement horizontal. Les vues configurées supportent également les fixtures multi-méthodes (`POST /api/...`) et les séquences d’`actions` interactives (`fill`, `click`, `reload`, `assert_text`, `assert_url`).
3. **Revue adversariale, chasse aux bugs exécutable et tests durables (`bug_hunt.py`)** :
   - Le coordinateur et les workers sont guidés pour ajouter des tests automatisés pérennes dans la suite du dépôt, couvrir les cas limites, respecter les garde-fous passés (`project_bugs`) et fournir une `baseline` rouge→vert pour tout correctif.
   - Le `reviewer` et le `merge-reviewer` retournent des `findings` structurés hors critères (`critical`/`high` bloque la validation ou la fusion).
   - Avec `--bug-hunt` (à l’`init` ou via `sf qa policy PROJET --bug-hunt on`), un rôle dédié `bug-hunter` chasse des défauts supplémentaires et fournit des `repro_command` exécutées en sandbox par le contrôleur : seuls les bugs confirmés (ou `critical`/`high` non exécutables) déclenchent la réparation ; les sondes non reproductibles sont écartées comme `unconfirmed`.
4. **QA proactive autonome (`sf qa run` / `/qa` dans le terminal)** : audite `dev` (ou `--rev`) sans attendre de demande humaine — rejoue les checks et toute la mémoire de régression, explore l’interface web (liens et contrôles non destructifs), lance `qa-auditor` avec confirmation sandbox, déduplique les bugs et peut créer automatiquement des demandes SF, cartes Kanban Mimpli ou issues GitHub.
5. **Registre de bugs, garde-fous et métriques (`sf bug` / `/bug` / `sf metrics`)** : chaque bug signalé manuellement alimente le taux d’échappement et les garde-fous réinjectés dans les prochaines demandes ; chaque défaut bloqué par SF (preuve, régression, santé web, revue, bug-hunter, QA) est comptabilisé automatiquement.

## Brancher au Kanban intégré de Mimpli

`sf kanban install` relie bidirectionnellement SoftwareFactory au fichier `~/.local/state/mimpli/kanban.json` surveillé en direct par Mimpli :

- **Mimpli → `sf`** : un LaunchAgent macOS (`com.agentdouble.softwarefactory-kanban`) utilise `WatchPaths` (avec `AbandonProcessGroup` pour laisser les workers détachés vivre après le passage). Chaque nouvelle carte `Todo` liée à un projet Git enregistre le projet si besoin, soumet la demande (`source="mimpli:<uuid>"`, en incluant les éventuelles réponses `replies` ajoutées avant le lancement) et lance l’exécution dans la limite `--max-parallel` (2 par défaut). Glisser une carte en échec ou interrompue dans `Todo` la relance via `resume`. On peut répondre sur **n’importe quelle carte** : sur une carte `Idées agent` ou `Todo` avant lancement, les réponses sont conservées dans `replies` et transmises au coordinateur dès le passage en `Todo` (et transmises à l’agent Idées si la carte est refusée) ; sur une tâche en file (`queued`), elles sont rattachées comme notes utilisateur ; sur une exécution en cours, elles restent en attente et s’appliquent automatiquement dès la fin du passage ; depuis `Review` ou `Attention`, elles déclenchent directement la révision sur la même PR ou répondent à la question. Glisser une carte dans **`Merge`** enfile ses PR auprès de l’agent **Mergeur** (résolution de conflits avec `dev` sans force-push, vérification, revue et fusion sur `dev`, puis passage auto en `Done`). Pour chaque projet où l’option **Idées** (`/ideas` ou `sf ideas policy`) est activée, dès que la colonne **`Idées agent`** tombe à `0`, l’agent **Idées** génère jusqu’à `4` propositions guidées par le principe configuré en consultant la colonne repliable **`Idées refusées`** pour éviter toute répétition.
- **`sf` → Mimpli** : chaque nouvelle demande créée dans `sf` (terminal ou CLI) crée aussi sa carte dans Mimpli, et toutes les cartes liées se mettent à jour en direct (`In Progress`, étape active, puces de PR cliquables, `Review` une fois vérifié, mise en évidence `Attention` en cas de question ou d’échec, `Done` après fusion via `/merge-agent`).
- **Révision de PR depuis `sf`** : `/modifier <consigne>` (ou `/modifier #12 <consigne>`) et `sf revise #12 "<consigne>"` utilisent le même moteur de révision intelligent (`revision-router` cible uniquement les workers concernés ou demande au coordinateur d’ajuster le plan si des fichiers ou critères changent), annulent toute file `/merge-agent` en attente sur la PR, et poussent sur la même PR existante avant de rejouer preuves, captures et revue.

Pickagent peut appeler `import-orch` puis `run` avec l’identifiant retourné ou laisser `work` consommer la file. Le branchement aux boards et la politique de fusion appartiennent à chaque projet.

## Ce que le contrôleur vérifie

Le coordinateur choisit une tâche pour un changement simple et découpe les demandes plus larges. Par défaut, il peut planifier jusqu’à six tâches et le contrôleur lance jusqu’à deux workers en parallèle. `--max-tasks` et `--parallel` ajustent ces limites à l’inscription du projet. Le plan contient les critères d’acceptation, les fichiers et les dépendances. Le contrôleur rejette les cycles, les chemins protégés et deux tâches indépendantes qui revendiquent le même fichier. Chaque worker dispose de son propre worktree et reçoit les changements de ses prérequis.

Le contrôleur compare les fichiers réellement modifiés au périmètre annoncé et construit les commits dans un dépôt de travail isolé. Il lance les checks sur leur résultat combiné. Un agent de revue en lecture seule inspecte ensuite le candidat dans un autre checkout et rend un résultat motivé pour chaque critère. Un échec déclenche une tentative avec le diagnostic et le dernier candidat intégré, dans la limite des tentatives configurées.

SQLite conserve les demandes et les événements. Un verrou par demande empêche deux contrôleurs de lancer la même exécution. Les sous-processus gérés conservent le verrou pendant leur vie. En cas d’arrêt brutal, la reprise conserve les traces et ouvre une nouvelle tentative à partir du dernier candidat enregistré, dans la limite des essais disponibles. La durée des demandes est illimitée par défaut. Pour fixer une échéance commune à toutes les tentatives, passer `--timeout SECONDES` à `sfactory init`. Les anciens profils à 900 secondes passent en durée illimitée. Les autres durées personnalisées sont conservées.

Une demande interrompue ou en échec peut être reprise avec `sf resume ID` (ou `sf run ID --resume`) ou, dans le terminal, en la sélectionnant avec `/demandes` puis `/reprendre` (ou `/reprendre <consigne>` pour guider une nouvelle tentative). Sans consigne supplémentaire, si un candidat est déjà assemblé, le contrôleur relance d’abord la capture PR, les preuves, les tests et la revue sans refaire coder les workers, puis répare si un échec réel subsiste.

Les worktrees, sorties d’agents, logs des checks et rapports `review.json` restent disponibles sous `~/.local/state/softwarefactory/runs/<id>/`. Le rapport de revue relie le verdict au SHA. `SFACTORY_HOME` ou l’option globale `--home` change le répertoire d’état. Utiliser ce runtime pour des dépôts de confiance sur la machine de développement. Une fusion ou un déploiement relève du circuit GitHub du projet.

## Preuves par critère

Pour chaque nouvelle demande (`proof_version: 2`), le coordinateur s’appuie d’abord sur un digest compact du dépôt (`repo_digest` : arborescence filtrée, manifests/scripts, workflows CI, runtimes, commits récents) et sur les **tests natifs durables** du dépôt dans `checks` (fichiers de test assignés aux workers, avec détection des suites à zéro test et revue de couverture par le `reviewer`). `plan.proofs` reste disponible mais optionnel et plafonné à 1 500 caractères par commande afin d’éviter la génération de scripts inline volumineux ; les demandes existantes (`proof_version: 1`) conservent leur validation stricte historique. Chaque tâche peut aussi inclure de courts `hints` (fichiers, symboles, lignes repérés) transmis au worker, et une erreur de validation du plan déclenche une réparation JSON ciblée à faible effort (`coordinator-repair`) sans relancer le coordinateur depuis zéro.

Lorsqu’une preuve explicite est fournie dans `plan.proofs`, sa commande exerce le produit puis écrit une seule ligne `SFACTORY_OBSERVED <valeur mesurée>`. Une mesure utilise un code de sortie zéro, y compris quand sa valeur diffère de la valeur attendue. Le contrôleur fait la comparaison. Un scénario ignoré, une exception ou une observation absente ou ambiguë donne un résultat sans conclusion et empêche la validation. Le reviewer contrôle que la mesure porte sur le comportement demandé. Dans le pilote, `python3 -B probe.py persist` enregistre le mode compact puis lance un nouveau processus pour le relire.

Pour un bug, `baseline` décrit le symptôme à reproduire sur le commit initial. Le contrôleur y rejoue la même commande avant les travaux. Pour une nouvelle fonctionnalité ou une propriété déjà satisfaite, ce champ vaut `null`. Les fichiers déclarés dans `test_files` sont comparés à leur version initiale. Chaque mesure dispose de son propre checkout. `sfactory status ID` expose le SHA, la commande, la valeur attendue, la valeur observée et le chemin du journal.

En cas d’écart attribué à une tâche, le contrôleur transmet le diagnostic à une nouvelle session de ce worker sur le dernier candidat intégré. Pour une erreur partagée, un problème d’environnement ou une objection en revue, un agent en lecture seule identifie les tâches à corriger ou signale le blocage. Le nouveau candidat repasse toutes les preuves et les contrôles du projet avant la revue.

Après la validation locale, SoftwareFactory vérifie chaque PR de tâche publiée sur sa référence GitHub `refs/pull/N/merge`. Il teste les critères attribués à la tâche et à ses prérequis, les critères partagés et les contrôles du projet. La PR du candidat approuvé est vérifiée à sa publication avec tous les critères. Les droits GitHub de lecture des PR et d’écriture des commentaires et statuts de commit sont nécessaires. Le rapport publié sur la PR identifie la base, la tête et le commit de fusion testé. Le statut GitHub `SoftwareFactory/proofs` pointe sur ce rapport. Les sorties détaillées restent dans le dossier local de la demande.

Quand la cible ou la tête avance, relancer `sfactory verify-pr ID`. La commande vérifie à nouveau les parents du commit avant publication. Le caractère obligatoire du statut avant fusion se configure dans les règles de la branche cible sur GitHub. Le dernier résultat de chaque PR figure dans `pr_verifications`, indépendamment du verdict local du candidat.

## Mémoire de test par projet

`sfactory memory boutique` affiche les parcours dont une commande a mesuré le résultat attendu sur un candidat validé en revue. Chaque parcours conserve ses étapes, sa commande, ses fichiers de test figés, la valeur attendue et les liens vers la première et la dernière exécution vérifiées. Les demandes précédentes qui possèdent déjà ces preuves alimentent aussi la mémoire. Le catalogue se reconstruit depuis la base SQLite du même `SFACTORY_HOME`, pour le nom de projet et le dépôt concernés.

À la demande suivante, le contrôleur rejoue les parcours sur le commit de départ. Un parcours devient obligatoire si la mesure réussit sur cette base ou si son historique Git contient une version où le comportement a été établi. Un parcours issu d’une branche encore indépendante et dont le comportement n’a pas été retrouvé sur cette base reste consultable dans `plan.pending_journeys`. Le coordinateur reçoit ces résultats pour concevoir les parcours de la nouvelle fonctionnalité.

Par exemple, une demande vérifie que le choix « compact » persiste après redémarrage. Une demande ultérieure ajoute une densité « large ». Même si son plan ne mentionne que « large », le contrôleur rejoue le parcours « enregistrer compact, redémarrer, relire » sur le candidat et sur la version de fusion de chaque PR. Une régression sur le candidat déclenche le diagnostic et la correction dans le budget de la demande.

Si le pilote de test a été déplacé, le coordinateur peut recréer la commande à partir des étapes conservées. Le contrôleur exige la même observation sur la base puis sur le candidat. La revue vérifie que la nouvelle commande exerce toujours le parcours initial. Une recréation validée garde l'identifiant et l'historique du parcours. Les étapes `memory-base`, `memory-recreation`, `regression` et `merge-regression` sont visibles dans `sfactory status ID`.

## Vérification du design web

`sfactory design configure PROJET design.json` enregistre les vues du projet. Les demandes soumises ensuite figent ce profil. Le contrôleur construit le commit dans un checkout dédié, ouvre chaque vue dans Chromium à 390 et 1 440 px, attend le sélecteur visible et capture toute la page. Il mesure les familles réellement utilisées pour les glyphes du texte HTML. Les graisses d’une même famille sont regroupées. Le navigateur utilise les fichiers de ce checkout et les réponses de test déclarées dans `fixtures`. Installer Chromium avec `uv run playwright install chromium` ou disposer de Chrome local.

Exemple pour une boutique dont le build produit `dist/`. Chaque image de référence est accompagnée de ce qu’elle illustre. Les références sont facultatives.

```json
{
  "font": "Inter",
  "build": [["npm", "ci", "--offline"], ["npm", "run", "build"]],
  "mounts": {"/": "dist"},
  "views": [{
    "id": "factures", "path": "/factures/", "ready": "main h1",
    "forbidden": [{"within": ".page-heading", "text": "Votre espace financier"}]
  }],
  "references": [
    {"kind": "like", "image": "exemples/titre-simple.png", "note": "Le titre porte seul la hiérarchie."},
    {"kind": "avoid", "image": "exemples/surtitre.png", "note": "Le surtitre répète le titre."}
  ]
}
```

Un site HTML statique peut omettre `build` et `mounts` pour servir la racine du dépôt. Pour une application pré-rendue, `mounts` associe les préfixes d’URL à des dossiers du build et `fixtures` associe les chemins d’API GET à leurs réponses JSON. Utiliser des données de recette. Les commandes de build passent par le sandbox habituel et disposent du cache local pour les installations hors ligne.

Les écarts de police et les textes explicitement interdits déclenchent la boucle de correction. Le reviewer du moteur de la demande reçoit les captures, les références annotées et les textes visibles avec leur emplacement. Il explique les formulations décoratives et soumet les ambiguïtés à l’utilisateur. `sfactory answer ID garder` ou `sfactory answer ID retirer`, puis `sfactory run ID`, reprend la vérification du même candidat. La décision s’applique à ce texte à cet emplacement dans le projet. Les PR des demandes configurées passent également le contrôle sur leur commit de fusion.

| Commande | Usage |
| --- | --- |
| `sfactory design show PROJET` | Retrouver les vues, les références et les décisions enregistrées. |
| `sfactory design check PROJET --job ID` | Tester le candidat exact d’une demande existante. `--rev REF` teste une révision du dépôt local, par défaut `dev`. |
| `sfactory design decide PROJET RAPPORT CLÉ garder` | Accepter le texte ou la différence désignée dans le rapport. `retirer` mémorise le refus. Rejouer ensuite le contrôle. |
| `sfactory design baseline PROJET RAPPORT VUE` | Choisir explicitement les deux captures comme références de cette vue pour les prochaines demandes. |
| `sfactory design screenshots PROJET --pr NUMÉRO` | Ajouter ou actualiser les captures dans la description d’une PR existante, y compris après fusion. |

Chaque rapport JSON relie les captures, les textes examinés et le verdict au SHA. Une capture approuvée permet de comparer les pixels à largeur identique et de montrer l’image des différences. Une modification intentionnelle peut devenir la nouvelle référence par la commande `baseline`. Les exemples annotés guident l’appréciation du reviewer dès le premier passage.

### Captures dans les PR

Le coordinateur identifie les tâches qui modifient l’interface et prévoit comment montrer le résultat avec des données de test. À l’ouverture ou à la mise à jour d’une PR de tâche ou du candidat, sfactory rend le commit de la PR et insère ses captures dans la description. Il reconnaît aussi les fichiers web et les vues Swift des anciens plans. Les PNG restent accessibles avec les droits du dépôt GitHub sur la branche `sfactory-previews/pr-N`. Les liens ciblent le commit des images. Une nouvelle publication actualise la même section et conserve le texte des contributeurs.

Pour le web, Chromium capture les vues à 390 et 1 440 px. Pour associer une vue à certains fichiers, ajouter par exemple `"paths": ["src/factures/*", "templates/facture.html"]` dans sa configuration. Un changement partagé qui ne correspond à aucune vue précise déclenche la capture de toutes les vues. Sans profil design, le contrôleur détecte automatiquement un frontend avec `package.json` (`build`) et lockfile (à la racine ou dans `frontend/`, `web/`, `client/`, `app/`), exécute l’installation hors ligne et le build dans le sandbox puis sert `dist/` / `build/` / `out/`, ou sinon cherche un `index.html` statique.

Sur macOS, pour une app AppKit construite avec SwiftPM, sfactory repère un XCTest qui montre la modification. Dans un checkout temporaire, il capture la fenêtre ou la vue après son remplissage et attend la réussite du test. Il publie uniquement la vue de l’app.

Pour un autre environnement graphique, le coordinateur peut confier au worker un exécutable versionné `.sfactory/capture`. Ce programme reçoit un dossier de sortie vide puis les chemins modifiés. Il lance le parcours de l’interface et écrit une ou plusieurs captures PNG, par exemple `panier.png`. Ce parcours prend en charge les vues concernées par la PR et s’exécute dans le sandbox du projet. Les captures vides sont rejetées.

Si le rendu d’une PR de tâche échoue, sfactory indique que la capture est en attente dans la description et renvoie le diagnostic au worker responsable dans la limite des tentatives de la demande. Une erreur de publication GitHub entraîne un nouvel essai avant la vérification du candidat. `sfactory status ID` expose le détail dans `pr_screenshots`. La commande `sfactory design screenshots PROJET --pr NUMÉRO` permet aussi de rafraîchir une PR à la demande et utilise le commit de fusion si elle a déjà été fusionnée.

## Utiliser la bibliothèque

```python
from softwarefactory import Factory

factory = Factory()
factory.register("boutique", "/chemin/vers/boutique")
job = factory.submit("boutique", "Conserver le filtre après rechargement", source="support:184")
result = factory.run(job)
print(result["state"], result["candidate"], result["artifacts"])
```

Pour fournir un autre moteur d’agents, passer `Factory(agent=adaptateur)`. Le protocole `Agent.invoke` reçoit le rôle, le prompt, le checkout, le dossier de sortie, l’échéance monotone (`None` si la durée est illimitée), le descripteur du verrou et le modèle. Le coordinateur renvoie un plan conforme à `PLAN`. Pour un projet en vérification automatique, son champ `checks` contient au moins une liste d’arguments, par exemple `[["python3", "-m", "unittest", "discover", "-s", "tests"]]`. Le worker modifie les fichiers attribués et le reviewer renvoie un verdict conforme à `REVIEW`. Les vérifications et l’autorisation de publication restent dans le contrôleur.

## Vérifier le framework

```sh
uv run --locked python -m unittest discover -s tests -v
```

La suite utilise de vrais dépôts Git, des worktrees, SQLite, des sous-processus et le sandbox de checks. Les réponses des agents et l’API GitHub sont contrôlées dans les tests automatisés. Le pilote en début de document exécute les agents Codex réels. Les choix d’architecture et les sources de recherche figurent dans [le cadre de conception](FRAMEWORK.md).
