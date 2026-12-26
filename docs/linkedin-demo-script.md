# Script de démo LinkedIn (30 secondes)

Prérequis : l’API Render répond sur `/health`, l’UI Streamlit pointe vers cette API, le quota du jour n’est pas épuisé.

## Déroulé

1. **0–4 s** — Ouvrir l’UI. Montrer le voyant vert et la jauge de quota dans la barre latérale.
2. **4–8 s** — Choisir `api-memory-leak`, canal **Chat Web**, cliquer **Ajouter un exemple avec email/token**.
3. **8–16 s** — Cliquer **Lancer le triage**. Attendre `waiting_approval`. Montrer le diagnostic, le runbook cité et le compteur de PII masquées. Aucune action n’est encore exécutée.
4. **16–22 s** — Cliquer **Recharger depuis le checkpoint SQLite**. Le même `run_id` revient en pause : l’état a survécu au rechargement.
5. **22–27 s** — Cliquer **Approuver l’action**. Le statut passe à `completed` et un reçu apparaît.
6. **27–30 s** — Descendre sur le score d’évaluation et le tableau des spans, puis télécharger le JSON de trace.

## Brouillon de post

J’ai construit un agent de triage d’incidents Ops/SRE, pas seulement un prompt.

La checklist « Everything you need to take an agent to production » dit que ce qui sépare un prototype d’un agent utilisable, c’est l’infrastructure autour du modèle. Dans cette démo :

- l’incident arrive par un chat ou un webhook, puis devient un contrat unique ;
- les logs, runbooks et outils passent par une passerelle, sans exposer les secrets à l’agent ;
- les emails, tokens et IP sont masqués avant l’appel au modèle ;
- un plafond journalier protège le budget d’inférence ;
- le graphe s’arrête avant toute remédiation et attend une validation humaine ;
- l’état survit à un rechargement, parce qu’il est checkpointé dans SQLite ;
- chaque run expose une trace OpenTelemetry, un coût estimé et un score d’évaluation.

Les données sont synthétiques, et les quotas sont volontairement bas. Le but n’est pas d’automatiser la production, c’est de montrer le parcours complet : diagnostiquer, expliquer, demander l’accord, puis agir une seule fois.

Démo : [URL Streamlit]
API : [URL Render]
Code : https://github.com/realnribal/ops-triage-agent
