-- schema/fantasy_weeks.sql: add any season in team_schedule that has no fantasy weeks yet (24 weeks: 21 regular + 3 playoff, Monday-Sunday, week 1 =
-- the Monday of the week of the season's first game). The table itself is in tables.sql. Additive: ON CONFLICT skips weeks that exist, so it never touches
-- existing rows or dependent views. To rebuild one season, delete just that season's rows first:  DELETE FROM fantasy_weeks WHERE season_id = '22026';

WITH season_starts AS (
    SELECT
        season_id,
        MIN(game_date) AS first_game_date
    FROM team_schedule
    GROUP BY season_id
),
week1_monday AS (
    SELECT
        season_id,
        -- ISODOW: Monday=1 ... Sunday=7. Subtracting (isodow-1) days walks
        -- back to the Monday of the week containing the first game.
        first_game_date - (EXTRACT(ISODOW FROM first_game_date)::INT - 1) AS week1_start
    FROM season_starts
)
INSERT INTO fantasy_weeks (season_id, week_number, week_start_date, week_end_date, is_playoff_week)
SELECT
    w.season_id,
    n AS week_number,
    w.week1_start + (n - 1) * 7 AS week_start_date,
    w.week1_start + (n - 1) * 7 + 6 AS week_end_date,
    (n > 21) AS is_playoff_week
FROM week1_monday w
CROSS JOIN generate_series(1, 24) AS n
ORDER BY w.season_id, n
ON CONFLICT (season_id, week_number) DO NOTHING;
