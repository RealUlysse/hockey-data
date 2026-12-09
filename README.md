# hockey-data

Ingestion des données NHL : matchs, rosters, blessures, positions et temps de
jeu par force de jeu, dans une base SQLite unique.

Le package possède le schéma. Tout ce qui n'est pas un fait observable vit
ailleurs : cette base ne contient que ce qui s'est passé sur la glace et ce qui
est publié sur les joueurs. `import-legacy` retire d'office toute table que ce
package ne définit pas.

## Installation

```bash
python3 -m venv .venv
.venv/bin/pip install -e . pytest
```

## Base

Par défaut : `data/hockey.db` (override `--db` ou `$HOCKEY_DB`).

```bash
.venv/bin/hockey-data init
.venv/bin/hockey-data import-legacy --from <ancienne base>.db
.venv/bin/hockey-data status
```

`import-legacy` copie une base existante, puis retire les tables étrangères au
schéma (`prune_foreign_tables`) : un fichier importé peut porter des caches ou
des tables dérivées d'un autre outil, qui n'ont rien à faire dans une base de
faits.

## Ingestion

```bash
# dataset historique complet (calendrier + totaux + Yahoo)
.venv/bin/hockey-data build --seasons 2023-24,2024-25,2025-26,2026-27

# Yahoo uniquement (settings, semaines, joueurs disponibles)
.venv/bin/hockey-data yahoo --league-id <league>

# matchs d'une saison + promotion des boxscores
.venv/bin/hockey-data sync-games --season 2025-26
.venv/bin/hockey-data sync-games --season 2025-26 --from 2025-11-01 --to 2025-11-01

# calendrier complet (matchs non joués inclus)
.venv/bin/hockey-data schedule --seasons 2023-24,2024-25,2025-26,2026-27

# rosters NHL (positions, équipes)
.venv/bin/hockey-data sync-rosters --season 2025-26

# correspondance ids NHL <-> ids de la base
.venv/bin/hockey-data crosswalk

# blessures ESPN + snapshot quotidien (source='daily')
.venv/bin/hockey-data injuries

# présences NHL -> temps de jeu par force (repli sur les rapports HTML)
.venv/bin/hockey-data shifts --seasons 2025-26,2026-27

# positions multi Yahoo (C/LW/RW), session Yahoo requise
.venv/bin/hockey-data auth-import-browser --browser brave
.venv/bin/hockey-data yahoo-positions --league-id <league>

# contrôle d'intégrité: matchs joués sans présences / splits NULL
.venv/bin/hockey-data status
```

**Ordre d'un import quotidien** : `schedule` → `sync-games` → **`shifts`** →
`crosswalk` → `injuries`.

Le feed JSON des présences ne sert plus à rien (0 ligne pour tous les matchs) :
`shifts` retente chaque match dont `shift_games.status` n'est pas `ok` et
bascule sur les rapports HTML de la LNH. Sans lui, `sync-games` promeut des
`es/pp/sh_seconds` NULL, et `status` émet un avertissement.

`injuries` écrit `player_availability` (état courant) **et** une ligne
`player_availability_history` par joueur (`source='daily'`), ce qui rend les
saisons futures rejouables sans Wayback.

## Historique de disponibilité

Reconstruit `player_availability_history` depuis les snapshots Wayback
d'`espn.com/nhl/injuries` (cache local, rate-limité) :

```bash
.venv/bin/hockey-data availability-history --season 2025-26 --cache data/wayback
```

## Overrides manuels

Prioritaires sur ESPN, jamais écrasés par `injuries` :

```bash
.venv/bin/hockey-data availability --player-id 8478402 --status ir
.venv/bin/hockey-data availability --player-id 8478402 --clear
```

## Session Yahoo

```bash
.venv/bin/hockey-data auth-import-browser --browser brave
.venv/bin/hockey-data auth-login            # navigateur, login manuel
.venv/bin/hockey-data auth-status --check
```

## Tests

```bash
.venv/bin/pytest -q
```
