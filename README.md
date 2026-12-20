# two_words

A Python + PostgreSQL pipeline that turns NBA game logs into a **LOCK / HOLD / PASS** call for Sleeper's Lock-In Mode: after a player's game, lock that score into a lineup slot or hold for a better game later in the fantasy week?

> The name is an homage to our Sleeper league, "Two Words".

## How the call is made

A score is compared with the player's own ceiling, not a flat league bar: `lock_bar = GREATEST(35, mean + 0.5 * stddev)`. At or above the bar is LOCK. Below it, PASS if no games remain that week, otherwise HOLD. The chance that locking now is the right call comes from history for LOCK rows (`nba_lock_win_rate`) and from a fitted curve for HOLD/PASS rows (`percentage_to_lock`). The roster lens (`lineup.py`) adds what your other players can still score. Full chain and every test behind it: [docs/methodology.md](docs/methodology.md).

## Status (Dec 2026)

- Live for the 2026-27 season, fully automated: `scripts/daily.py` runs every morning and hourly on game nights (launchd), loads games, checks them against independent sources, reads Sleeper's lock flags and reports problems with a Mac notification.
- Lock bar calibrated with a train/validate backtest (floor 35, multiplier 0.5, edge over a naive rule about +1.7 per player-week on both). Team-level context (pace, ratings, home/away) was tested exhaustively and rejected. Position-based scoring was investigated and its findings are logged, not wired in. See [docs/findings.md](docs/findings.md).
- Refactor complete (Dec 2026): 123 Python files became 13 scripts, 69 SQL files became six, 15 docs became six, and the project has its own database, `two_words`. Tag `pre-refactor` is the old layout.

## Layout

```text
scripts/    one file per job, each with subcommands (python scripts/<file>.py --help)
  daily.py          morning/hourly routine, health check, launchd schedule
  ingest_nba.py     schedule, players, box scores, injury reasons, current teams
  ingest_sleeper.py league, rosters, matchups, transactions, crosswalk, injuries, lock flags, drafts
  backfill_nba.py   history and repairs: fouls, minutes, absences, bio, draft history, whole seasons
  locks.py          lock decisions per team per week (infer, record, corrections, ruling)
  lock_report.py    your daily LOCK/HOLD/PASS report
  lineup.py         lineup and roster-lens math (pure functions)
  roster_tools.py   free agents, waiver bids, trades
  league_reports.py standings check, luck, opponent scouting
  verify.py         independent checks: audit, live, season, preflight, golden, cascade
  calibrate.py      lock-bar grid and validate, hold-curve fit, full pipeline rebuild
  analysis.py       research reports (age curve, draft picks, distribution)
  common.py         database connection and shared constants
schema/     tables.sql, score_views.sql, lock_views.sql, league_views.sql, sync_weekly_effective.sql, fantasy_weeks.sql
tests/      test_pipeline.py (unit tests) and golden/ (frozen results, gitignored)
docs/       rules.md, runbook.md, methodology.md, findings.md, schema.md
config/     .env with database credentials (gitignored)
```

## Data sources

- **nba_api** (stats.nba.com): box scores, schedule, play-by-play (technical and flagrant fouls), current teams. Uses `BoxScoreTraditionalV3` and `ScoreboardV3`; the V2 versions return no data for 2025-26.
- **Sleeper** (`api.sleeper.app`, public): rosters, transactions, matchup structure, injury status, and the lock flags that say which game each starter is locked to. Sleeper is never the source for how many points a player scored.
- **nbainjuries**: official NBA injury report, used to label an absence as injury or coach's decision.

## Getting started

macOS, Python 3.13 (pyenv), PostgreSQL (Homebrew). Credentials in `config/.env`. Run everything from the project root.

```bash
python scripts/daily.py run --dry-run      # read the plan
python scripts/daily.py run                # load yesterday and verify
python scripts/lock_report.py              # your LOCK/HOLD/PASS read
python scripts/daily.py health             # one line per area
python tests/test_pipeline.py              # unit tests
DB_NAME=two_words_dev python scripts/calibrate.py rebuild   # rebuild the lock tree on a sandbox copy
```

`DB_NAME` selects the database for every script (default `two_words`). Try changes on a copy first. Day-to-day operation: [docs/runbook.md](docs/runbook.md). What must never be broken: [docs/rules.md](docs/rules.md).

## License

MIT, see [LICENSE](LICENSE).
