"""Shared by every script: the database connection, league constants and a few small helpers. Import from here, never redefine."""
import os
import time
from datetime import date

import psycopg2

try:
    from dotenv import load_dotenv
    load_dotenv()          # optional: reads .env so DB_NAME, DB_HOST and so on can live there
except ImportError:
    pass

# --- league and model constants ---
TRAIN_SEASONS = ("22021", "22022", "22023")      # lock-bar backtest: train on these, validate on the next two
VALIDATE_SEASONS = ("22024", "22025")
REPLACEMENT_LEVEL = 30                            # score assumed for a PASS (no game cleared the bar); fixed on purpose
MAX_WEEK = 24                                     # 21 regular-season weeks + 3 playoff weeks
REAL_TEAM_IDS = set(range(1610612737, 1610612767))   # the 30 NBA franchises


def get_connection():
    """One Postgres connection. DB_NAME picks the database: unset = live, DB_NAME=two_words_dev = the sandbox copy."""
    return psycopg2.connect(
        host=os.environ.get("DB_HOST", "127.0.0.1"),
        port=int(os.environ.get("DB_PORT", 5432)),
        dbname=os.environ.get("DB_NAME", "postgres"),
        user=os.environ.get("DB_USER", "devinlong"),
    )


def get_current_season_id(conn):
    """The live season_id ('22026') from current_season_config, the same row the SQL views read. The caller owns the connection."""
    cur = conn.cursor()
    cur.execute("SELECT season_id FROM current_season_config WHERE id = 1")
    row = cur.fetchone()
    cur.close()
    if row is None:
        raise RuntimeError("current_season_config has no row: deploy schema/tables/create_tables.sql first")
    return row[0]


# --- NBA season naming: the season starts in October ---
def season_start(d: date) -> int:
    return d.year if d.month >= 10 else d.year - 1


def season_id_for(d: date) -> str:
    """2026-02-14 -> '22025', this project's season_id format."""
    return f"2{season_start(d)}"


def nba_season(d: date) -> str:
    """2026-02-14 -> '2025-26', the string nba_api asks for."""
    y = season_start(d)
    return f"{y}-{(y + 1) % 100:02d}"


# --- retries: stats.nba.com times out at random, and one slow call must not lose a game or a day ---
def with_retries(fn, what, tries=4):
    """Run an NBA API call, pausing 5s, 10s, 20s between attempts. Database errors are never wrapped in this."""
    for attempt in range(1, tries + 1):
        try:
            return fn()
        except Exception as e:
            if attempt == tries:
                raise
            wait = 5 * 2 ** (attempt - 1)
            print(f"  {what}: {type(e).__name__}, retrying in {wait}s ({attempt}/{tries - 1})")
            time.sleep(wait)
