# SoftwareFactory

Cadre de fonctionnement proposé · 22 novembre 2026

La CLI `sfactory`, la bibliothèque Python et le pilote sont disponibles. Le [guide du framework](README.md) décrit les capacités exécutables et les commandes. Ce document conserve les choix de conception et les extensions envisagées.

SoftwareFactory transforme une demande en changement **vérifié sur une version précise**. Un agent reçoit et qualifie les demandes. Un coordinateur décide du découpage et lance les agents. Un contrôleur conserve l’état et applique les règles de passage. Le même circuit traite une demande manuelle et un signal automatique une fois leurs informations ramenées au même format.

## Principes repris des sources

| Source | Pratique retenue | Application dans SoftwareFactory |
| --- | --- | --- |
| Lauren Tan décrit le passage de Grok Bot à Cursor Projects et le regroupement des signalements liés. | Donner au coordinateur le contexte de plusieurs demandes quand elles peuvent partager une cause. | Commencer par un agent par tâche. Confier au coordinateur les lots liés et les travaux réellement décomposables. [Entretien, 42:09–45:26](https://www.youtube.com/watch?v=MN9dGgmLyso&t=2529s) |
| Dans sa conférence, Tan décrit des erreurs recopiées depuis le dépôt et la vérification de l’application en fonctionnement. | Ancrer les contraintes stables dans l’architecture, les types, le lint et les tests. Donner aux agents un outil pour exercer le produit. | Transformer une correction récurrente en contrôle reproductible. Fournir un parcours et une preuve attendue par fonctionnalité. [AI Engineer CODE](https://ai.engineer/talks/O_zcc6Xl12g-all-code-is-slop-except-mine) · [Guide pstack](https://github.com/cursor/plugins/blob/main/pstack/docs/guide/06-verify-and-ship.md) |
| Anthropic décrit la délégation dynamique et l’évaluation du résultat dans l’environnement. | Employer un coordinateur quand le nombre ou la nature des sous-tâches dépend du problème. Mesurer le résultat réel. | Exécuter directement les tâches simples et vérifier l’état obtenu après exécution. [Architecture des agents](https://www.anthropic.com/research/building-effective-agents) · [Évaluations d’agents](https://www.anthropic.com/research/demystifying-evals-for-ai-agents) |
| StrongDM décrit des scénarios de bout en bout conservés hors du dépôt et des substituts aux services externes. | Vérifier certains cas d’acceptation dans un environnement contrôlé, avec des scénarios protégés de l’agent qui implémente. | Rendre les critères visibles. Garder le jeu d’évaluation indépendant et utiliser des données de test pour les effets externes. [StrongDM Software Factory](https://factory.strongdm.ai/) |

Les volumes et taux de revert de Grok Bot décrivent leur équipe et leur environnement. L’efficacité du cadre proposé se mesurera sur les mêmes cas exécutés avec et sans SoftwareFactory, avec les mêmes critères d’acceptation.

## Du signal à la livraison

```mermaid
flowchart TD
    A[Demande manuelle, issue ou échec de parcours] --> B[Agent de qualification]
    B --> C[Registre des demandes et tâche qualifiée]
    C --> D[Coordinateur]
    D --> E[Contrôleur d'exécution]
    E --> F[Agent de développement dans un worktree]
    F --> G[Vérification indépendante du candidat]
    G -->|Échec corrigeable dans le budget| E
    G -->|Vérifié| H[Décision de fusion]
    H -->|Autorisé| I[GitHub confirme la fusion]
    I --> J[Suivi de la livraison et du déploiement]
    B -->|Information indispensable manquante| K[Décision humaine]
    E -->|Limite atteinte ou état incertain| K
    G -->|Critère ambigu| K
    H -->|Approbation requise| K
```

| Rôle | Responsabilité | Pouvoir au pilote |
| --- | --- | --- |
| Agent de qualification | Rattacher la demande à un projet, lire le contexte autorisé, distinguer ce qui est observé de ce qui est supposé, détecter les doublons et préparer les critères. | Proposer, rattacher ou demander une précision. |
| Coordinateur | Choisir une exécution directe ou un lot, poser les dépendances, définir les périmètres d’écriture et synthétiser les résultats. | Demander des lancements au contrôleur dans la limite du projet. |
| Contrôleur | Valider les décisions, réserver les ressources, faire avancer l’état, associer les preuves, arrêter ou reprendre une exécution. | Agir selon les règles et les autorisations enregistrées. |
| Agent de développement | Reproduire le problème quand c’est possible, modifier le code, exécuter les tests locaux et préparer la PR. | Écrire dans son worktree et publier sur la branche de la tâche si le projet l’autorise. |
| Vérificateur | Rejouer les critères sur un checkout propre, inspecter le diff, vérifier le comportement et enregistrer les preuves. | Lire le candidat, exécuter le harness et produire un verdict. |
| Responsable humain | Trancher l’intention, les changements sensibles et la fusion au pilote. | Autoriser une action déterminée pour un candidat déterminé. |

### Qualifier puis regrouper

1. Enregistrer le signal avec son identifiant stable, sa provenance, sa date et le projet résolu dans le registre. La répétition du même événement retourne la demande existante et son état.
2. Comparer avec les dossiers ouverts du même projet. Deux messages similaires donnent un rapprochement à examiner. Une reproduction commune ou une signature d’erreur concordante permet de rattacher les demandes au même dossier. Conserver chaque lien source.
3. Décrire le comportement attendu, la version observée, les données de test disponibles et le périmètre. Une demande ambiguë peut donner lieu à un diagnostic en lecture seule. Une décision de produit nécessaire bloque l’implémentation jusqu’à clarification.
4. Transmettre une tâche qualifiée au coordinateur. Un texte provenant d’une issue ou d’un ticket fournit du contexte. Les outils, commandes et accès proviennent du registre du projet et de la politique du contrôleur.

### Décider combien d’agents lancer

- **Un agent** pour un bug reproductible, une correction ciblée ou un travail touchant un seul parcours.
- **Un coordinateur et des agents en parallèle** lorsque les tâches ont des critères distincts et des périmètres d’écriture disjoints. Chaque tâche reçoit son identifiant, son checkout et sa branche. Le coordinateur attend les dépendances et demande une vérification de l’ensemble intégré.
- **Des travaux séquencés** quand ils modifient la même zone ou dépendent du même contrat. Si plusieurs symptômes suggèrent une cause commune, lancer d’abord une investigation, puis découper sur la base de ses résultats.

Une tâche routinière peut suivre un chemin fixe. Une tâche plus ouverte peut être redécoupée par le coordinateur dans le nombre d’agents, la durée et le budget autorisés. Lui-même soumet des demandes de lancement typées au contrôleur, qui reste l’unique point d’exécution.

## Informations qui circulent

| Objet | Champs indispensables | Source de vérité proposée |
| --- | --- | --- |
| Signal | Source, identifiant externe, projet, date, référence au contenu. | Journal d’entrée. |
| Tâche | Identifiant et version, liens vers les signaux, résultat attendu, périmètre, dépendances, critères, politique et budget. | Plan `orchestre.yaml` et métadonnées de qualification liées par identifiant stable. |
| Tentative | Tâche et version, numéro de tentative, identifiant d’exécution, agent, worktree, base Git, durée, dernière activité, état, raison d’arrêt. | Registre des tentatives du contrôleur. Les statuts de tâche restent dans le plan. |
| Candidat | Tête Git, branche ou PR, résultat et preuves pour chaque critère, version du harness, version réellement exécutée. | Artefacts du vérificateur et checks de la PR. |
| Décision | Action, candidat, autorisation, horodatage, résultat observé. | Journal d’action et confirmation par le système concerné. |

Exemple de tâche logique. L’adaptateur projette `acceptance` dans `done_when` et conserve les identifiants des critères pour rattacher les preuves. Le contenu illustre le contrat proposé et reste indépendant du schéma YAML actuel.

```yaml
schema_version: 1
id: SF-001
revision: 1
project_id: demo-web
source_refs:
  - manual:settings-reset-demo
objective: Conserver le réglage de densité après rechargement.
observed: Le réglage revient à sa valeur par défaut après rechargement.
scope:
  areas: [preferences]
  allowed_paths: [src/preferences/**, tests/preferences/**]
acceptance:
  - id: A1
    outcome: Le choix compact persiste après rechargement.
    check: preferences.density.persist
  - id: A2
    outcome: Une session neuve utilise la valeur par défaut.
    check: preferences.density.default
depends_on: []
budget:
  max_attempts: 2
  max_elapsed_minutes: 45
  max_parallel_workers: 1
delivery: approval_required
```

Les limites de l’exemple sont des réglages de départ pour le pilote. Le lancement enregistre d’abord la tentative avec une clé dérivée de la tâche, de sa version et du numéro d’essai. Après une interruption, le contrôleur rapproche cette tentative des processus, sessions, branches et PR connus avant d’en démarrer une autre. Une tentative précédente rendue invalide ne peut plus publier un verdict pour la tâche active. Si l’existence du processus ou la réalisation d’une action externe reste incertaine, le contrôleur consigne le blocage pour réconciliation.

| Étape | Passage documenté |
| --- | --- |
| Reçue → qualifiée | Projet résolu, contexte suffisant, critères vérifiables et budget fixé. |
| Qualifiée → en cours | Tentative réservée, dépendances satisfaites, exécution identifiée. |
| En cours → à vérifier | Commit candidat identifié, PR ou branche et rapport disponibles. |
| À vérifier → à corriger | Critère en échec, résultat reproductible, budget restant. La correction reprend le même dossier. |
| À vérifier → vérifiée | Critères satisfaits sur le candidat et preuves disponibles. Tout nouveau commit invalide le verdict précédent. |
| Vérifiée → à approuver → fusionnée | Autorisation attachée au candidat, contrôles sur l’intégration avec la cible, fusion confirmée dans GitHub. |
| Fusionnée → livrée | Artefact identifié et présent dans l’environnement prévu, avec un parcours de contrôle ou une vérification adaptée. |
| Étape active → bloquée | Motif, preuves, état externe le plus récent et condition de reprise. |

## Vérifier le produit et protéger la fusion

Pour chaque projet pilote, choisir un parcours réel. Sa *Feature Map* indique le point d’entrée, les prérequis, le chemin dans l’interface, l’état observable et le moyen de le réinitialiser. Le kit de vérification fournit les commandes de démarrage, un contrôle d’état, le pilotage du produit et la collecte des preuves. Pour une interface web, un parcours à 390 px contrôle les interactions concernées sur le candidat prévu. Un scénario peut vérifier l’état via une assertion sur l’UI rechargée ou une lecture côté application, puis joindre une trace ou une vidéo pour expliquer le résultat. [Guide pstack](https://github.com/cursor/plugins/blob/main/pstack/docs/guide/06-verify-and-ship.md) · [Trace Viewer de Playwright](https://playwright.dev/docs/trace-viewer)

1. **Reproduire.** Quand le changement corrige un bug, confirmer le symptôme sur la base avec les mêmes données de test. Un écart de version ou un environnement défaillant reçoit un verdict distinct.
2. **Exécuter les contrôles.** Typage, lint, tests ciblés et parcours en fonctionnement selon la tâche. Pour chaque critère, joindre `pass`, `fail` ou `inconclusive`, une commande ou un scénario, le SHA testé et l’emplacement de la preuve. Un simple code de sortie positif du worker indique la fin du processus.
3. **Vérifier indépendamment.** Le vérificateur récupère le candidat par SHA. Les contrôles requis et leurs résultats proviennent du harness de confiance ou de la CI. Si le correctif modifie les tests, relire ces changements et rejouer au moins un contrôle indépendant protégé. Une preuve visuelle est utile pour le jugement produit, et une assertion vérifie l’état attendu.
4. **Fusionner le candidat autorisé.** Vérifier que l’autorisation porte sur la tête actuelle et que les checks requis couvrent aussi son intégration avec la branche cible. Utiliser une merge queue si le dépôt en dispose et si la CI traite `merge_group`. Sinon, appliquer les protections de branche et revérifier après toute mise à jour requise. Conserver le SHA fusionné et la référence des preuves. [Merge queue GitHub](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/configuring-pull-request-merges/managing-a-merge-queue)
5. **Confirmer l’environnement.** Pour une livraison déployée, associer le commit fusionné à l’artefact construit, à son identifiant de déploiement et au résultat d’un parcours de contrôle sur l’environnement visé. GitHub est l’autorité pour la fusion et la plateforme de livraison pour la version déployée.

Le profil de projet fixe les commandes autorisées, les branches, les chemins protégés et les budgets. Au pilote, les agents travaillent sur une branche isolée et avec des données de test. Les permissions de fusion et de promotion appartiennent au circuit de livraison. Les changements touchant les droits, les données réelles ou la production passent par une décision humaine sur l’action précise. Les preuves sont consultables par les personnes qui ont accès au projet et débarrassées des secrets et données personnelles inutiles.

### Corriger le système après un échec répété

Sur une même erreur, conserver le diff et le test qui la détecte. Si l’erreur est objectivement définissable, choisir le contrôle le plus proche du code qui l’empêche ou l’explique, par exemple une API qui impose un chemin valide ou une règle de lint avec la correction attendue. Vérifier que le mauvais exemple est rejeté et qu’un usage légitime passe. Nettoyer les anciens exemples qui enseignent le défaut. Quand la correction dépend du jugement métier, faire évoluer le critère, la Feature Map ou le skill et tester la modification sur un cas connu et un cas voisin.

## Intégration proposée avec l’existant

| Élément constaté localement | Réutilisation proposée |
| --- | --- |
| `projet.yaml` contient les dépôts, chemins et, pour certains projets, des specs et commandes d’application. | Ajouter un profil de vérification uniquement au projet pilote. |
| `task.yaml` conserve les demandes compactes. `orchestre.yaml` contient notamment `source_request`, `status` et `done_when`. | Garder les deux fonctions. Relier chaque tâche à sa source stable et à ses critères identifiés. Utiliser les chemins d’écriture et de verrouillage existants. |
| Les skills `split-orchestre-tasks`, `execute-orchestre-tasks` et `launcher-review` couvrent la transformation, le lancement en worktree et la revue. | Appeler les points d’entrée existants avec des identifiants explicites. Le contrôleur ajoute les contraintes de budget, d’exclusion entre tentatives et de reprise. |
| `journeys.yaml` et `test-runs.yaml` décrivent et historisent les parcours. | Sélectionner un scénario précis et garantir son exécution sur le checkout du candidat, avec un runtime et des données de test isolés. |
| Pickagent Boucles déclenche les étapes liées et son checkout local filtre les nœuds déjà visités. | Utiliser Pickagent comme déclencheur et point de suivi. Porter l’état de la boucle de correction et ses décisions de reprise dans un contrôleur exécutable. |

Le pilote peut tourner sur le Mac principal ou sur la machine de développement du projet. Pour les projets nécessitant un build Apple, Caffeine peut compiler ou vérifier à partir d’un commit précis dans sa copie dédiée, suivant l’environnement partagé. Le verdict du vérificateur est indépendant du choix du modèle et de la machine qui a produit le correctif.

## Pilote et passage à l’échelle

**Premier lot.** Un dépôt de test ou un projet explicitement choisi, une demande saisie à la main, un parcours connu, un agent de développement et un vérificateur. Le cas de densité ci-dessus constitue un scénario reproductible si un environnement de démonstration est retenu. L’agent remet une branche ou une PR avec preuves. La fusion reste une décision explicite.

**Tests d’acceptation du fonctionnement.**

| Situation | Résultat attendu |
| --- | --- |
| Le signal identique arrive deux fois. | Une seule demande et une seule tentative active. |
| Deux demandes proches ont des causes différentes. | Deux tâches distinctes, chacune avec son contexte. |
| Deux demandes décrivent le même défaut reproductible. | Une investigation commune avec les deux sources traçables. |
| Le processus s’arrête juste après un lancement ou une ouverture de PR. | La reprise rattache l’exécution ou la PR existante, ou bloque en conservant l’incertitude. |
| L’agent déclare le correctif terminé alors que le parcours échoue. | Échec enregistré sur le critère, correction bornée ou arrêt, aucune validation. |
| La tête de la PR change après la vérification. | Verdict et autorisation périmés, nouveau contrôle requis. |
| Deux correctifs indépendants passent séparément et échouent ensemble. | Le contrôle du candidat intégré bloque sa fusion. |
| La demande nécessite une promotion ou sort du périmètre convenu. | Décision humaine enregistrée et état lisible avant tout effet externe. |

**Mesure.** Sur un même petit corpus de tâches, relever la part de demandes menées à un résultat vérifié, le temps médian entre demande et preuve, les reprises humaines et le coût total par résultat vérifié. Compter aussi les régressions observées après fusion, y compris celles réparées par une nouvelle PR. Inclure les échecs, les cas bloqués et les appels de vérification dans les dénominateurs ou les coûts. Examiner les traces avant d’interpréter une évolution sur un petit échantillon.

**Extension.** Après le pilote, ajouter une source automatique en mode observation et vérifier les rattachements proposés sur de vrais exemples avant d’autoriser les lancements. Introduire ensuite deux agents sur des tâches indépendantes et vérifier leur résultat combiné. Une éventuelle fusion automatique pour une classe de changements limitée exige une décision explicite, la réussite des cas d’acceptation du circuit et des preuves traçables jusqu’au candidat intégré. Le périmètre, le budget et la promotion restent paramétrables par projet.

Un skill réutilisable de vérification par projet serait pertinent après le premier pilote réussi. Il documenterait comment rendre un parcours exécutable pour un agent et produire des preuves liées à un SHA, en s’appuyant sur les skills de parcours existants.
