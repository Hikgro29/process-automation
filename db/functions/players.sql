-- The Players module (stage 3): segments, campaigns and VIP levels.
--
-- n8n reads the tabs of the "Players and reports" sheet and passes them to
-- these functions as they are: an array of rows keyed by the header, every
-- cell as text or a number. A mistake in a tab raises an error that names the
-- tab and the cell, so the team sees it instead of a silently wrong result.
-- Such functions are STABLE, never IMMUTABLE: PostgreSQL may evaluate an
-- IMMUTABLE call with constant arguments early, while planning a query, even
-- in a CASE branch that never runs, and its error would stop the whole query.
-- "Studio time" is Europe/Chisinau.

-- ---------------------------------------------------------------------------
-- Building blocks
-- ---------------------------------------------------------------------------

-- One value of the "Settings" tab (columns Setting, Value, Meaning).
CREATE OR REPLACE FUNCTION setting_text(p_settings jsonb, p_key text) RETURNS text
LANGUAGE plpgsql STABLE AS $$
DECLARE
    v_value text;
BEGIN
    SELECT btrim(r ->> 'Value') INTO v_value
    FROM jsonb_array_elements(p_settings) AS r
    WHERE lower(btrim(r ->> 'Setting')) = lower(p_key)
    LIMIT 1;
    IF coalesce(v_value, '') = '' THEN
        RAISE EXCEPTION 'Settings tab: "%" is missing or empty', p_key;
    END IF;
    RETURN v_value;
END
$$;

-- A number from the "Settings" tab: "1 000" and "1,000" are 1000.
CREATE OR REPLACE FUNCTION setting_number(p_settings jsonb, p_key text) RETURNS numeric
LANGUAGE sql STABLE AS $$
    SELECT sheet_number(format('Settings tab, %s', p_key), setting_text(p_settings, p_key))
$$;

-- The studio's calendar day of a moment.
CREATE OR REPLACE FUNCTION studio_date(p_at timestamptz) RETURNS date
LANGUAGE sql STABLE AS $$
    SELECT (p_at AT TIME ZONE 'Europe/Chisinau')::date
$$;

-- The segments of the day are written, so the campaigns may run. The nightly
-- recalculation writes a whole day in one transaction: one row means all.
CREATE OR REPLACE FUNCTION segments_ready(p_date date) RETURNS boolean
LANGUAGE sql STABLE AS $$
    SELECT EXISTS (SELECT 1 FROM player_segments WHERE segment_date = p_date)
$$;

-- The row of a campaign in the "Campaigns" tab (columns Campaign, Enabled,
-- Who, Offer, Days, Goal, Text ru, Text ro, Text en).
CREATE OR REPLACE FUNCTION campaign_row(p_campaigns jsonb, p_campaign text) RETURNS jsonb
LANGUAGE plpgsql STABLE AS $$
DECLARE
    v_row jsonb;
BEGIN
    SELECT r INTO v_row
    FROM jsonb_array_elements(p_campaigns) AS r
    WHERE lower(btrim(r ->> 'Campaign')) = lower(p_campaign)
    LIMIT 1;
    IF v_row IS NULL THEN
        RAISE EXCEPTION 'Campaigns tab has no row "%"', p_campaign;
    END IF;
    RETURN v_row;
END
$$;

-- Is a campaign switched on? Enabled is yes, true or 1; anything else is off.
CREATE OR REPLACE FUNCTION campaign_enabled(p_campaigns jsonb, p_campaign text) RETURNS boolean
LANGUAGE sql STABLE AS $$
    SELECT lower(btrim(coalesce(campaign_row(p_campaigns, p_campaign) ->> 'Enabled', '')))
           IN ('yes', 'true', '1')
$$;

-- The push text of a campaign in a language, from the "Campaigns" tab, with
-- its placeholders filled in from p_values, e.g. {"gift": "200"}. An empty
-- text, or a placeholder left over (a typo such as {gfit}), is a mistake in
-- the tab: it raises an error instead of reaching the players. So does a value
-- that is missing (JSON null): replace() would turn the whole text into NULL.
CREATE OR REPLACE FUNCTION campaign_text(p_campaigns jsonb, p_campaign text,
                                         p_language text, p_values jsonb) RETURNS text
LANGUAGE plpgsql STABLE AS $$
DECLARE
    v_text text := btrim(coalesce(
        campaign_row(p_campaigns, p_campaign) ->> ('Text ' || p_language), ''));
    v_item record;
BEGIN
    IF v_text = '' THEN
        RAISE EXCEPTION 'Campaigns tab: % has no "Text %"', p_campaign, p_language;
    END IF;
    FOR v_item IN SELECT key, value FROM jsonb_each_text(coalesce(p_values, '{}')) LOOP
        IF v_item.value IS NULL THEN
            RAISE EXCEPTION 'Campaigns tab: "Text %" of % has no value for {%}',
                p_language, p_campaign, v_item.key;
        END IF;
        v_text := replace(v_text, '{' || v_item.key || '}', v_item.value);
    END LOOP;
    IF v_text ~ '\{[^{}]*\}' THEN
        RAISE EXCEPTION 'Campaigns tab: "Text %" of % has an unknown placeholder %',
            p_language, p_campaign, substring(v_text FROM '\{[^{}]*\}');
    END IF;
    RETURN v_text;
END
$$;

-- A link to the "VIP players" tab for the team's messages, or NULL until the
-- sheet is set up (`make n8n-setup` writes players_sheet_id and players_vip_gid).
CREATE OR REPLACE FUNCTION vip_tab_link() RETURNS text
LANGUAGE sql STABLE AS $$
    SELECT CASE WHEN coalesce(sheet_id, '') = '' THEN NULL
                ELSE format('https://docs.google.com/spreadsheets/d/%s/edit#gid=%s',
                            sheet_id, coalesce(nullif(gid, ''), '0'))
           END
    FROM (SELECT (SELECT value FROM app_settings WHERE key = 'players_sheet_id') AS sheet_id,
                 (SELECT value FROM app_settings WHERE key = 'players_vip_gid') AS gid) AS s
$$;

-- Money in the team's messages: '$1,120.00'.
CREATE OR REPLACE FUNCTION money_text(p_amount numeric) RETURNS text
LANGUAGE sql IMMUTABLE AS $$
    SELECT '$' || to_char(coalesce(p_amount, 0), 'FM999,999,990.00')
$$;

-- A count with its noun: '1 push', '96 pushes'.
CREATE OR REPLACE FUNCTION count_text(p_count bigint, p_one text, p_many text) RETURNS text
LANGUAGE sql IMMUTABLE AS $$
    SELECT p_count || ' ' || CASE WHEN p_count = 1 THEN p_one ELSE p_many END
$$;

-- ---------------------------------------------------------------------------
-- Nightly recalculation: fresh data, then stage, value, RFM and churn risk
-- ---------------------------------------------------------------------------

-- Is the game data fresh? The Night asks first. The history of `make backfill`
-- stops on its last day: without new sessions every player would soon look
-- gone, and the morning campaigns would act on data that stopped coming.
-- Fresh means a session in the last p_max_age; the alert is the admin's
-- message when it is not.
CREATE OR REPLACE FUNCTION game_data_fresh(p_at timestamptz DEFAULT now(),
                                           p_max_age interval DEFAULT interval '36 hours')
RETURNS jsonb
LANGUAGE sql STABLE AS $$
    WITH last_session AS (
        SELECT max(started_at) AS started_at FROM sessions WHERE started_at <= p_at
    ), verdict AS (
        SELECT started_at,
               coalesce(started_at > p_at - p_max_age, false) AS fresh,
               CASE WHEN started_at IS NULL THEN 'there is no game data'
                    ELSE 'no new game data since ' || to_char(
                        started_at AT TIME ZONE 'Europe/Chisinau', 'Mon FMDD, HH24:MI')
               END AS problem
        FROM last_session
    )
    SELECT jsonb_build_object(
        'fresh', fresh,
        'last_session_at', started_at,
        'alert', CASE WHEN NOT fresh THEN
                     E'🚨 Automation alert · for admin\n'
                     || 'Players · Night: ' || problem || '. '
                     || E'Segments were not recalculated, so the campaigns wait.\n'
                     || 'Run make backfill or make live.'
                 END)
    FROM verdict
$$;

-- The segments of the studio day of p_at: one row per player registered by
-- then. The day's rows are replaced, other days stay. Only what happened
-- before p_at counts, so any past night can be recalculated.
--   stage, first match: new (registered less than 7 days ago), churned (30+
--     days without playing), sleeping (14+), at_risk (high churn risk), active;
--   value_tier: whale (whale_usd_30d or more paid in 30 days), payer, non_payer;
--   churn_risk, the player compared with himself; none for a new player
--     (nothing to compare with yet) and for a churned one (already gone):
--     drop: in the last 7 days fewer than half the sessions of his usual week
--       in the 4 weeks before (since registration if later, 7 days at least);
--     gap: away longer than two of his usual gaps between days with play
--       (the median over 35 days), and at least 3 days;
--     both signals high, one medium, none low;
--   RFM, payers only: days since the last payment, payments and money in 90
--     days, each scored 1-5 by percentile among the payers, then a group.
-- Days are 24 hours: p_at - interval '7 days' would keep the clock time of the
-- session's time zone, an hour off across a change of summer time, and n8n's
-- session is not in UTC. Returns the counts of the day.
CREATE OR REPLACE FUNCTION recalculate_segments(p_at timestamptz, p_settings jsonb)
RETURNS jsonb
LANGUAGE plpgsql AS $$
DECLARE
    v_day         date        := studio_date(p_at);
    v_whale_usd   numeric     := setting_number(p_settings, 'whale_usd_30d');
    v_7_days_ago  timestamptz := p_at - 7 * interval '24 hours';
    v_30_days_ago timestamptz := p_at - 30 * interval '24 hours';
    v_35_days_ago timestamptz := p_at - 35 * interval '24 hours';
    v_90_days_ago timestamptz := p_at - 90 * interval '24 hours';
    v_counts      jsonb;
BEGIN
    -- One recalculation at a time: a second call waits for the first one, then
    -- replaces its rows instead of failing on their primary key.
    PERFORM pg_advisory_xact_lock(hashtext('recalculate_segments'));
    DELETE FROM player_segments WHERE segment_date = v_day;

    WITH registered AS (
        -- seconds_before: the window before the last 7 days, 28 days at most,
        -- shorter for a player registered less than 35 days ago
        SELECT id, registered_at,
               registered_at > v_7_days_ago AS is_new,
               extract(epoch FROM v_7_days_ago - greatest(v_35_days_ago, registered_at))
                   AS seconds_before
        FROM players
        WHERE registered_at <= p_at
    ), last_sessions AS (
        SELECT player_id, max(started_at) AS started_at
        FROM sessions
        WHERE started_at < p_at
        GROUP BY player_id
    ), recent_sessions AS (       -- the 35 days the churn risk looks at
        SELECT player_id, started_at
        FROM sessions
        WHERE started_at >= v_35_days_ago AND started_at < p_at
    ), session_counts AS (
        SELECT player_id,
               count(*) FILTER (WHERE started_at >= v_7_days_ago) AS last_week,
               count(*) FILTER (WHERE started_at < v_7_days_ago) AS sessions_before
        FROM recent_sessions
        GROUP BY player_id
    ), play_days AS (             -- the UTC dates with a session
        SELECT DISTINCT player_id, (started_at AT TIME ZONE 'UTC')::date AS day
        FROM recent_sessions
    ), usual_gaps AS (            -- the median of the days between two days with play
        SELECT player_id, percentile_cont(0.5) WITHIN GROUP (ORDER BY gap) AS days
        FROM (SELECT player_id, day - lag(day) OVER (PARTITION BY player_id ORDER BY day) AS gap
              FROM play_days) AS gaps
        WHERE gap IS NOT NULL     -- fewer than 2 days with play: no usual gap
        GROUP BY player_id
    ), activity AS (
        SELECT r.id AS player_id, r.is_new,
               -- days since the last session, or since registration
               extract(epoch FROM p_at - coalesce(l.started_at, r.registered_at))
                   / 86400 AS days_away,
               coalesce(c.last_week, 0) AS last_week,
               coalesce(c.sessions_before, 0) AS sessions_before,
               r.seconds_before,
               g.days AS usual_gap
        FROM registered AS r
        LEFT JOIN last_sessions AS l ON l.player_id = r.id
        LEFT JOIN session_counts AS c ON c.player_id = r.id
        LEFT JOIN usual_gaps AS g ON g.player_id = r.id
    ), churn AS (
        SELECT a.player_id, a.is_new, s.inactive_days,
               CASE WHEN a.is_new THEN NULL               -- nothing to compare with yet
                    WHEN s.inactive_days >= 30 THEN NULL  -- churned: already gone
                    WHEN s.drop_signal AND s.gap_signal THEN 'high'
                    WHEN s.drop_signal OR s.gap_signal THEN 'medium'
                    ELSE 'low'
               END AS churn_risk
        FROM activity AS a
        CROSS JOIN LATERAL (SELECT
            floor(a.days_away) AS inactive_days,
            -- fewer than half of his usual week in the last 7 days. His usual
            -- week is sessions_before * 7 * 86400 / seconds_before; compared
            -- without dividing, because numeric division rounds (8 / 28 * 7 is
            -- 2.00000000000000000003) and exactly half must not be a drop.
            -- Less than a week before the last 7 days says nothing about him.
            a.seconds_before >= 7 * 86400
                AND a.last_week * 2 * a.seconds_before < a.sessions_before * 7 * 86400
                AS drop_signal,
            -- away longer than two of his usual gaps, and 3 days at least
            a.days_away > greatest(2 * coalesce(a.usual_gap, 0), 3) AS gap_signal) AS s
    ), paid AS (                  -- successful payments, before the store fee
        SELECT player_id,
               floor(extract(epoch FROM p_at - max(paid_at)) / 86400) AS r_days,
               coalesce(sum(amount_gross) FILTER (WHERE paid_at >= v_30_days_ago), 0) AS usd_30_days,
               count(*) FILTER (WHERE paid_at >= v_90_days_ago) AS f,
               coalesce(sum(amount_gross) FILTER (WHERE paid_at >= v_90_days_ago), 0) AS m
        FROM payments
        WHERE status = 'success' AND paid_at < p_at
        GROUP BY player_id
    ), payers AS (
        -- RFM: the fifth of the payers a player is in, 1 + floor(5 x percent_rank),
        -- and 5 for the top value; equal values share a rank, so a score.
        -- Fewer days since the last payment is better.
        SELECT player_id, usd_30_days,
               least(5, 1 + floor(5 * percent_rank() OVER (ORDER BY r_days DESC))) AS r_score,
               least(5, 1 + floor(5 * percent_rank() OVER (ORDER BY f))) AS f_score,
               least(5, 1 + floor(5 * percent_rank() OVER (ORDER BY m))) AS m_score
        FROM paid
    ), written AS (
        INSERT INTO player_segments (player_id, segment_date, stage, value_tier,
                                     r_score, f_score, m_score, rfm_group, churn_risk)
        SELECT c.player_id, v_day,
               CASE WHEN c.is_new THEN 'new'
                    WHEN c.inactive_days >= 30 THEN 'churned'
                    WHEN c.inactive_days >= 14 THEN 'sleeping'
                    WHEN c.churn_risk = 'high' THEN 'at_risk'
                    ELSE 'active'
               END,
               CASE WHEN p.usd_30_days >= v_whale_usd THEN 'whale'
                    WHEN p.player_id IS NOT NULL THEN 'payer'
                    ELSE 'non_payer'
               END,
               p.r_score, p.f_score, p.m_score,
               CASE WHEN p.player_id IS NULL THEN NULL
                    WHEN p.r_score >= 4 AND p.f_score >= 4 THEN 'champions'
                    WHEN p.r_score <= 2 AND p.f_score >= 3 THEN 'at_risk'
                    WHEN p.f_score >= 4 THEN 'loyal'
                    WHEN p.r_score <= 2 AND p.f_score <= 2 THEN 'hibernating'
                    ELSE 'regular'
               END,
               c.churn_risk
        FROM churn AS c
        LEFT JOIN payers AS p ON p.player_id = c.player_id
        RETURNING stage, value_tier, churn_risk, rfm_group
    )
    SELECT jsonb_build_object(
        'date', v_day,
        'players', count(*),
        'stage', jsonb_build_object(
            'new', count(*) FILTER (WHERE stage = 'new'),
            'active', count(*) FILTER (WHERE stage = 'active'),
            'at_risk', count(*) FILTER (WHERE stage = 'at_risk'),
            'sleeping', count(*) FILTER (WHERE stage = 'sleeping'),
            'churned', count(*) FILTER (WHERE stage = 'churned')),
        'value_tier', jsonb_build_object(
            'non_payer', count(*) FILTER (WHERE value_tier = 'non_payer'),
            'payer', count(*) FILTER (WHERE value_tier = 'payer'),
            'whale', count(*) FILTER (WHERE value_tier = 'whale')),
        'churn_risk', jsonb_build_object(        -- new and churned players have none
            'low', count(*) FILTER (WHERE churn_risk = 'low'),
            'medium', count(*) FILTER (WHERE churn_risk = 'medium'),
            'high', count(*) FILTER (WHERE churn_risk = 'high')),
        'rfm_group', jsonb_build_object(         -- payers only
            'champions', count(*) FILTER (WHERE rfm_group = 'champions'),
            'loyal', count(*) FILTER (WHERE rfm_group = 'loyal'),
            'at_risk', count(*) FILTER (WHERE rfm_group = 'at_risk'),
            'hibernating', count(*) FILTER (WHERE rfm_group = 'hibernating'),
            'regular', count(*) FILTER (WHERE rfm_group = 'regular')))
    INTO v_counts
    FROM written;
    RETURN v_counts;
END
$$;
