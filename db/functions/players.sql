-- The Players module (stage 3): segments, campaigns and VIP levels.
--
-- n8n reads the tabs of the "Players and reports" sheet and passes them to
-- these functions as they are: an array of rows keyed by the header, every
-- cell as text or a number. Most mistakes in a tab raise an error that names
-- the tab and the cell, so the team sees them instead of a silently wrong
-- result; the docs list the exceptions.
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

-- ---------------------------------------------------------------------------
-- Campaigns at the player's local hour
-- ---------------------------------------------------------------------------
-- The 7-day limit and the 30 days of the whale task are 24-hour days:
-- p_at - interval '7 days' would keep the clock time of the session's time
-- zone, an hour off across a change of summer time, and n8n's session is not
-- in UTC. The Days of favourite_pack are studio days (see plan_campaigns).

-- A pack as players see it: 'crystals_medium' -> 'Crystals Medium'.
CREATE OR REPLACE FUNCTION pack_name(p_pack text) RETURNS text
LANGUAGE sql IMMUTABLE AS $$
    SELECT initcap(replace(p_pack, '_', ' '))
$$;

-- The pack a player bought most often (successful payments before p_at); on
-- a tie the dearer one, then by name. NULL for a player who never paid.
CREATE OR REPLACE FUNCTION favourite_pack(p_player_id bigint, p_at timestamptz) RETURNS text
LANGUAGE sql STABLE AS $$
    SELECT pack
    FROM payments
    WHERE player_id = p_player_id AND status = 'success' AND paid_at < p_at
    GROUP BY pack
    ORDER BY count(*) DESC, max(amount_gross) DESC, pack
    LIMIT 1
$$;

-- Is the player in the control group of this campaign for this departure?
-- A hash, not a random number: the same answer on every run, and nothing the
-- player does changes it. hashtext() may be negative, hence the double modulo
-- (abs() of -2^31 would overflow).
CREATE OR REPLACE FUNCTION control_group(p_player_id bigint, p_campaign text,
                                         p_cycle_key text, p_share numeric) RETURNS boolean
LANGUAGE sql IMMUTABLE AS $$
    SELECT ((hashtext(p_player_id::text || ':' || p_campaign || ':' || p_cycle_key)::bigint
             % 100) + 100) % 100 < p_share
$$;

-- The task for the VIP manager about a whale at risk: who the player is, what
-- they paid, when they last played. The last line links the "VIP players" tab
-- once the sheet is set up.
CREATE OR REPLACE FUNCTION whale_task_text(p_player_id bigint, p_at timestamptz,
                                           p_manager text, p_churn_risk text) RETURNS text
LANGUAGE sql STABLE AS $$
    SELECT concat_ws(E'\n',
        format('🐋 Whale at risk · for %s (VIP manager)', p_manager),
        format('%s · %s · %s · %s', p.nickname, p.language, p.country,
               CASE WHEN p.vip_level > 0 THEN 'VIP level ' || p.vip_level
                    ELSE 'no VIP level yet' END),
        format('Paid %s in 30 days, %s in all',
               money_text(paid.last_30_days), money_text(paid.total)),
        format('Last login %s ago. Churn risk: %s',
               count_text(floor(extract(epoch FROM p_at - seen.at) / 86400)::bigint,
                          'day', 'days'),
               p_churn_risk),
        'No push was sent: please reach out in person.',
        'VIP players: ' || vip_tab_link())  -- NULL until the sheet is set up: no line
    FROM players AS p
    CROSS JOIN LATERAL (
        SELECT sum(amount_gross) FILTER (WHERE paid_at >= p_at - 30 * interval '24 hours')
                   AS last_30_days,
               sum(amount_gross) AS total
        FROM payments
        WHERE player_id = p.id AND status = 'success' AND paid_at < p_at
    ) AS paid
    CROSS JOIN LATERAL (
        SELECT coalesce(max(started_at), p.registered_at) AS at
        FROM sessions
        WHERE player_id = p.id AND started_at < p_at
    ) AS seen
    WHERE p.id = p_player_id
$$;

-- One run of the "Players · Campaigns" workflow: who gets which campaign now.
-- Hourly (p_run_now false) it takes the players whose campaign hour
-- (campaign_local_hour in their own time zone) began within the last hour;
-- "Run now" takes everyone whose campaign hour has come today. Only players
-- with a segment of the studio day are candidates, so before the Night has
-- run nothing is planned. Each gets at most one campaign, the first that fits:
--   whale_at_risk:  a whale with a high churn risk; a task for the VIP manager
--                   instead of a push, and a row in the VIP manager's list;
--   favourite_pack: a payer with pushes on whose last purchase was on a
--                   studio day Days or more days ago; their most bought pack
--                   at Offer % off;
--   comeback_gift:  a sleeping non-payer with pushes on; Offer crystals.
-- Nobody who played (or, for favourite_pack, bought) today, nobody who got a
-- campaign message within message_gap_days, and each campaign once per
-- departure (cycle_key). Only what happened before p_at counts, so the
-- history can replay past days. control_share_pct % of the pushes become
-- control rows: written, never sent. Returns the counts and the new whale
-- tasks for Telegram.
CREATE OR REPLACE FUNCTION plan_campaigns(p_at timestamptz, p_run_now boolean,
                                          p_settings jsonb, p_campaigns jsonb) RETURNS jsonb
LANGUAGE plpgsql AS $$
DECLARE
    v_day       date := studio_date(p_at);
    v_day_start timestamptz := v_day::timestamp AT TIME ZONE 'Europe/Chisinau';
    v_hour      integer;
    v_gap       interval;
    v_share     numeric;
    v_manager   text;
    v_whale_on  boolean;
    v_pack_on   boolean;
    v_gift_on   boolean;
    v_gift      numeric;
    v_discount  numeric;
    v_pack_days integer;
    v_result    jsonb;
BEGIN
    -- An hourly run and a "Run now" never plan at the same time.
    PERFORM pg_advisory_xact_lock(hashtext('plan_campaigns'));

    v_hour := setting_number(p_settings, 'campaign_local_hour');
    v_gap := setting_number(p_settings, 'message_gap_days') * interval '24 hours';
    v_share := setting_number(p_settings, 'control_share_pct');
    v_manager := setting_text(p_settings, 'vip_manager');
    v_whale_on := campaign_enabled(p_campaigns, 'whale_at_risk');
    v_pack_on := campaign_enabled(p_campaigns, 'favourite_pack');
    v_gift_on := campaign_enabled(p_campaigns, 'comeback_gift');
    -- The numbers of a campaign are read, and must be numbers, only while it is on.
    IF v_gift_on THEN
        v_gift := sheet_number('Campaigns tab, comeback_gift Offer',
                               campaign_row(p_campaigns, 'comeback_gift') ->> 'Offer');
    END IF;
    IF v_pack_on THEN
        v_discount := sheet_number('Campaigns tab, favourite_pack Offer',
                                   campaign_row(p_campaigns, 'favourite_pack') ->> 'Offer');
        v_pack_days := sheet_number('Campaigns tab, favourite_pack Days',
                                    campaign_row(p_campaigns, 'favourite_pack') ->> 'Days');
    END IF;

    WITH due AS (
        -- players whose campaign hour has come, with the segment of the day
        SELECT p.id, p.language, p.push_enabled, p.registered_at,
               s.stage, s.value_tier, s.churn_risk
        FROM players AS p
        JOIN player_segments AS s ON s.player_id = p.id AND s.segment_date = v_day
        CROSS JOIN LATERAL (
            SELECT (v_day + make_interval(hours => v_hour)) AT TIME ZONE p.timezone AS at
        ) AS due_at
        WHERE due_at.at <= p_at
          AND (p_run_now OR due_at.at > p_at - interval '1 hour')
    ), candidates AS (
        -- the facts that decide, looked up only for players a campaign may fit
        SELECT d.*,
               coalesce(last.session_at, d.registered_at) AS last_seen,
               coalesce(last.session_at >= v_day_start, false) AS played_today,
               last.paid_at AS last_paid_at,
               EXISTS (SELECT 1 FROM player_messages AS m
                       WHERE m.player_id = d.id AND m.campaign <> 'vip_level_up'
                         AND m.created_at > p_at - v_gap AND m.created_at <= p_at)
                   AS messaged_lately
        FROM due AS d
        CROSS JOIN LATERAL (
            SELECT (SELECT max(started_at) FROM sessions
                    WHERE player_id = d.id AND started_at < p_at) AS session_at,
                   (SELECT max(paid_at) FROM payments
                    WHERE player_id = d.id AND status = 'success' AND paid_at < p_at) AS paid_at
        ) AS last
        WHERE (v_whale_on AND d.value_tier = 'whale' AND d.churn_risk = 'high')
           OR (v_pack_on AND d.push_enabled AND d.value_tier IN ('payer', 'whale'))
           OR (v_gift_on AND d.push_enabled AND d.stage = 'sleeping'
               AND d.value_tier = 'non_payer')
    ), fits AS (
        -- every campaign a candidate fits, with the key of the departure
        SELECT c.id, c.language, c.churn_risk, f.priority, f.campaign, f.cycle_key
        FROM candidates AS c
        CROSS JOIN LATERAL (VALUES
            (1, 'whale_at_risk', to_char(studio_date(c.last_seen), 'YYYY-MM-DD'),
             v_whale_on AND c.value_tier = 'whale' AND c.churn_risk = 'high'
                 AND NOT c.played_today),
            (2, 'favourite_pack', to_char(studio_date(c.last_paid_at), 'YYYY-MM-DD'),
             v_pack_on AND c.push_enabled AND c.value_tier IN ('payer', 'whale')
                 -- studio days: the answer holds all day, so a second run
                 -- the same day adds nothing; and nothing bought today
                 AND studio_date(c.last_paid_at) <= v_day - v_pack_days
                 AND c.last_paid_at < v_day_start),
            (3, 'comeback_gift', to_char(studio_date(c.last_seen), 'YYYY-MM-DD'),
             v_gift_on AND c.push_enabled AND c.stage = 'sleeping'
                 AND c.value_tier = 'non_payer' AND NOT c.played_today)
        ) AS f (priority, campaign, cycle_key, fits)
        WHERE f.fits
          AND NOT c.messaged_lately
          AND NOT EXISTS (SELECT 1 FROM player_messages AS m
                          WHERE m.player_id = c.id AND m.campaign = f.campaign
                            AND m.cycle_key = f.cycle_key)
    ), chosen AS (
        -- one campaign per player: the first that fits
        SELECT DISTINCT ON (id) * FROM fits ORDER BY id, priority
    ), planned AS (
        SELECT ch.id, ch.campaign, ch.cycle_key,
               ch.campaign <> 'whale_at_risk'
                   AND control_group(ch.id, ch.campaign, ch.cycle_key, v_share) AS is_control,
               -- the whale task is written for the VIP manager, in English
               CASE WHEN ch.campaign = 'whale_at_risk' THEN 'en' ELSE ch.language END AS language,
               CASE ch.campaign
                   WHEN 'whale_at_risk' THEN
                       whale_task_text(ch.id, p_at, v_manager, ch.churn_risk)
                   WHEN 'favourite_pack' THEN
                       campaign_text(p_campaigns, 'favourite_pack', ch.language,
                                     jsonb_build_object('pack', pack_name(favourite_pack(ch.id, p_at)),
                                                        'discount', v_discount))
                   ELSE
                       campaign_text(p_campaigns, 'comeback_gift', ch.language,
                                     jsonb_build_object('gift', v_gift))
               END AS body
        FROM chosen AS ch
    ), written AS (
        INSERT INTO player_messages AS m
            (player_id, campaign, cycle_key, channel, language, body, is_control, created_at)
        SELECT id, campaign, cycle_key,
               CASE WHEN campaign = 'whale_at_risk' THEN 'telegram_demo'
                    WHEN is_control THEN 'none'
                    ELSE 'push' END,
               language, body, is_control, p_at
        FROM planned
        ON CONFLICT (player_id, campaign, cycle_key) DO NOTHING
        RETURNING m.player_id, m.campaign, m.channel, m.body
    ), assigned AS (
        -- the whale joins the VIP manager's list; a VIP already there keeps their row
        INSERT INTO vip_players (player_id, manager, assigned_at)
        SELECT player_id, v_manager, p_at FROM written WHERE campaign = 'whale_at_risk'
        ON CONFLICT (player_id) DO NOTHING
    )
    SELECT jsonb_build_object(
        'ready', segments_ready(v_day),
        'day', v_day,
        'due', (SELECT count(*) FROM due),
        'pushes', count(*) FILTER (WHERE w.channel = 'push'),
        'control', count(*) FILTER (WHERE w.channel = 'none'),
        'tasks', count(*) FILTER (WHERE w.channel = 'telegram_demo'),
        'by_campaign', jsonb_build_object(
            'comeback_gift', jsonb_build_object(
                'push', count(*) FILTER (WHERE w.campaign = 'comeback_gift' AND w.channel = 'push'),
                'control', count(*) FILTER (WHERE w.campaign = 'comeback_gift' AND w.channel = 'none')),
            'favourite_pack', jsonb_build_object(
                'push', count(*) FILTER (WHERE w.campaign = 'favourite_pack' AND w.channel = 'push'),
                'control', count(*) FILTER (WHERE w.campaign = 'favourite_pack' AND w.channel = 'none')),
            'whale_at_risk', jsonb_build_object(
                'tasks', count(*) FILTER (WHERE w.campaign = 'whale_at_risk'))),
        'whale_tasks', coalesce(
            jsonb_agg(jsonb_build_object('player_id', w.player_id, 'nickname', p.nickname,
                                         'text', w.body)
                      ORDER BY w.player_id) FILTER (WHERE w.campaign = 'whale_at_risk'),
            '[]'))
    INTO v_result
    FROM written AS w
    JOIN players AS p ON p.id = w.player_id;
    RETURN v_result;
END
$$;

-- ---------------------------------------------------------------------------
-- Campaign effect and the daily summary
-- ---------------------------------------------------------------------------

-- What a campaign wants the player to do within 7 days of the message: come
-- back to the game or buy something. The whale task and the VIP
-- congratulation have no goal: they are not measured.
CREATE OR REPLACE FUNCTION campaign_goal(p_campaign text) RETURNS text
LANGUAGE sql IMMUTABLE AS $$
    SELECT CASE p_campaign
               WHEN 'comeback_gift' THEN 'came_back'
               WHEN 'favourite_pack' THEN 'bought'
           END
$$;

-- The name of a campaign in the team's messages and the "Campaign results" tab.
CREATE OR REPLACE FUNCTION campaign_title(p_campaign text) RETURNS text
LANGUAGE sql IMMUTABLE AS $$
    SELECT CASE p_campaign
               WHEN 'comeback_gift' THEN 'Comeback gift'
               WHEN 'favourite_pack' THEN 'Favourite pack'
               WHEN 'whale_at_risk' THEN 'Whale at risk'
               WHEN 'vip_level_up' THEN 'VIP level up'
           END
$$;

-- A week by its Monday: 'Dec 7–13', or 'Nov 30–Dec 6' across two months.
CREATE OR REPLACE FUNCTION week_text(p_week_start date) RETURNS text
LANGUAGE sql STABLE AS $$
    SELECT to_char(monday, 'Mon FMDD') || '–'
           || to_char(sunday, CASE WHEN extract(month FROM sunday) = extract(month FROM monday)
                                   THEN 'FMDD' ELSE 'Mon FMDD' END)
    FROM (SELECT p_week_start::timestamp AS monday,
                 (p_week_start + 6)::timestamp AS sunday) AS week
$$;

-- The share of a group that reached the goal, in % with one decimal; NULL
-- for an empty group. The effect is the difference of two such shares, so
-- the numbers the team reads add up: 12.4% - 5.3% = +7.1 pp.
CREATE OR REPLACE FUNCTION goal_share(p_reached integer, p_group integer) RETURNS numeric
LANGUAGE sql IMMUTABLE AS $$
    SELECT round(100.0 * p_reached / nullif(p_group, 0), 1)
$$;

-- Measure the campaign weeks that can be measured now and keep their counts
-- in campaign_results, once per week. A week (Monday to Sunday, studio time)
-- of a campaign with a goal is ready when its last message has had its 7
-- days: 14 days after its Monday. The horizon is p_at, or the last session
-- in the database if that is earlier: on a database the game stopped filling,
-- every player would look as if they never came back. A message reached its
-- goal with a session (came back) or a successful payment (bought) in the 7
-- days after it, days of 24 hours as in the campaigns. Pushes and the control
-- group are counted apart.
-- Returns {"evaluated": rows written, "weeks": ["2026-11-30", ...]}.
CREATE OR REPLACE FUNCTION evaluate_campaigns(p_at timestamptz DEFAULT now()) RETURNS jsonb
LANGUAGE sql AS $$
    WITH horizon AS (
        SELECT least(p_at, (SELECT max(started_at) FROM sessions)) AS at
    ), measured AS (
        -- the messages of campaigns with a goal, with their week
        SELECT m.player_id, m.campaign, m.channel, m.is_control, m.created_at,
               campaign_goal(m.campaign) AS goal,
               date_trunc('week', m.created_at AT TIME ZONE 'Europe/Chisinau')::date AS week_start
        FROM player_messages AS m
        WHERE campaign_goal(m.campaign) IS NOT NULL
    ), ready AS (
        -- the weeks that are complete and not measured yet
        SELECT DISTINCT ms.campaign, ms.week_start
        FROM measured AS ms, horizon
        WHERE (ms.week_start + 14)::timestamp AT TIME ZONE 'Europe/Chisinau' <= horizon.at
          AND NOT EXISTS (SELECT 1 FROM campaign_results AS r
                          WHERE r.campaign = ms.campaign AND r.week_start = ms.week_start)
    ), judged AS (
        SELECT ms.*,
               CASE ms.goal
                   WHEN 'came_back' THEN EXISTS (
                       SELECT 1 FROM sessions AS s
                       WHERE s.player_id = ms.player_id
                         AND s.started_at > ms.created_at
                         AND s.started_at <= ms.created_at + 7 * interval '24 hours')
                   ELSE EXISTS (
                       SELECT 1 FROM payments AS pay
                       WHERE pay.player_id = ms.player_id AND pay.status = 'success'
                         AND pay.paid_at > ms.created_at
                         AND pay.paid_at <= ms.created_at + 7 * interval '24 hours')
               END AS reached
        FROM measured AS ms
        JOIN ready USING (campaign, week_start)
    ), written AS (
        INSERT INTO campaign_results AS r
            (campaign, week_start, goal, sent, control, sent_reached, control_reached, evaluated_at)
        SELECT campaign, week_start, goal,
               count(*) FILTER (WHERE channel = 'push'),
               count(*) FILTER (WHERE is_control),
               count(*) FILTER (WHERE channel = 'push' AND reached),
               count(*) FILTER (WHERE is_control AND reached),
               p_at
        FROM judged
        GROUP BY campaign, week_start, goal
        ON CONFLICT (campaign, week_start) DO NOTHING  -- a run at the same time wrote it
        RETURNING r.week_start
    )
    SELECT jsonb_build_object(
        'evaluated', count(*),
        'weeks', coalesce(jsonb_agg(DISTINCT week_start ORDER BY week_start), '[]'))
    FROM written
$$;

-- The "Campaign results" tab: one row per measured week, keyed by the headers
-- in tab order (json keeps the order; jsonb would not). With fewer than 30
-- players in the control group one player more or less moves its share by 3
-- points or more, so the effect is not given.
CREATE OR REPLACE FUNCTION campaign_results_rows() RETURNS SETOF json
LANGUAGE sql STABLE AS $$
    SELECT json_build_object(
        'Campaign', campaign_title(r.campaign),
        'Week', r.week_start,
        'Goal', replace(r.goal, '_', ' '),
        'Sent', r.sent,
        'Control', r.control,
        'Reached goal with push, %', sheet_cell(share.push),
        'Reached goal in control, %', sheet_cell(share.control),
        'Effect, pp', CASE WHEN r.control < 30 THEN to_json('too few players to measure'::text)
                           ELSE sheet_cell(share.push - share.control) END,
        'Evaluated', studio_time(r.evaluated_at))
    FROM campaign_results AS r
    CROSS JOIN LATERAL (
        SELECT goal_share(r.sent_reached, r.sent) AS push,
               goal_share(r.control_reached, r.control) AS control
    ) AS share
    ORDER BY r.week_start, r.campaign
$$;

-- The 11:00 message to the studio head: the campaign messages of the studio
-- day before p_at, the effect of the last measured week and one push as an
-- example. Returns {text, day, pushes, control, tasks}: the pushes and the
-- control rows of comeback_gift and favourite_pack, and the whale tasks.
CREATE OR REPLACE FUNCTION campaign_day_summary(p_at timestamptz, p_settings jsonb)
RETURNS jsonb
LANGUAGE plpgsql STABLE AS $$
DECLARE
    v_day        date := studio_date(p_at) - 1;
    v_from       timestamptz := v_day::timestamp AT TIME ZONE 'Europe/Chisinau';
    v_to         timestamptz := (v_day + 1)::timestamp AT TIME ZONE 'Europe/Chisinau';
    v_order      text[] := ARRAY['comeback_gift', 'favourite_pack', 'whale_at_risk', 'vip_level_up'];
    v_week       date := (SELECT max(week_start) FROM campaign_results);
    v_day_lines  text;
    v_week_lines text;
    v_example    text;
    v_pushes     bigint;
    v_control    bigint;
    v_tasks      bigint;
BEGIN
    -- one line per campaign that wrote anything that day
    SELECT string_agg('• ' || campaign_title(c.campaign) || ': ' || CASE c.campaign
               WHEN 'whale_at_risk' THEN
                   count_text(c.messages, 'task', 'tasks') || ' for the VIP manager'
               WHEN 'vip_level_up' THEN
                   count_text(c.messages, 'congratulation', 'congratulations')
               ELSE
                   count_text(c.pushes, 'push', 'pushes') || ', '
                   || c.control || ' in the control group'
           END, E'\n' ORDER BY array_position(v_order, c.campaign)),
           coalesce(sum(c.pushes) FILTER (WHERE c.campaign <> 'vip_level_up'), 0),
           coalesce(sum(c.control), 0),
           coalesce(sum(c.messages) FILTER (WHERE c.campaign = 'whale_at_risk'), 0)
    INTO v_day_lines, v_pushes, v_control, v_tasks
    FROM (
        SELECT m.campaign, count(*) AS messages,
               count(*) FILTER (WHERE m.channel = 'push') AS pushes,
               count(*) FILTER (WHERE m.is_control) AS control
        FROM player_messages AS m
        WHERE m.created_at >= v_from AND m.created_at < v_to
          AND m.campaign = ANY (v_order)
        GROUP BY m.campaign
    ) AS c;

    -- the last measured week, its campaigns in the same order
    SELECT format('Last measured week, %s:', week_text(v_week)) || E'\n'
           || string_agg('• ' || campaign_title(r.campaign) || ': ' || CASE
                  WHEN r.control < 30 THEN
                      format('too few players to measure (control group %s, needs 30)', r.control)
                  WHEN r.sent = 0 THEN
                      format('no pushes were sent (%s in the control group)', r.control)
                  ELSE
                      format('%s%% %s with a push, %s%% without → %s pp (%s and %s players)',
                             to_char(share.push, 'FM990.0'), replace(r.goal, '_', ' '),
                             to_char(share.control, 'FM990.0'),
                             to_char(share.push - share.control, 'FMSG990.0'),
                             r.sent, r.control)
              END, E'\n' ORDER BY array_position(v_order, r.campaign))
    INTO v_week_lines
    FROM campaign_results AS r
    CROSS JOIN LATERAL (
        SELECT goal_share(r.sent_reached, r.sent) AS push,
               goal_share(r.control_reached, r.control) AS control
    ) AS share
    WHERE r.week_start = v_week;

    -- the first campaign push of the day (control rows have channel 'none')
    SELECT format('Example push (%s): %s', m.language, m.body)
    INTO v_example
    FROM player_messages AS m
    WHERE m.created_at >= v_from AND m.created_at < v_to
      AND m.channel = 'push' AND m.campaign IN ('comeback_gift', 'favourite_pack')
    ORDER BY m.id
    LIMIT 1;

    RETURN jsonb_build_object(
        'text', concat_ws(E'\n',
            format('📣 Player campaigns · for %s (studio head)',
                   setting_text(p_settings, 'studio_head')),
            format('Yesterday, %s:', to_char(v_day::timestamp, 'Mon FMDD')),
            coalesce(v_day_lines, '• No campaign messages'),
            coalesce(v_week_lines,
                     'No week has been measured yet: a week is measured 7 days after it ends.'),
            v_example),  -- no push that day: no example line
        'day', v_day,
        'pushes', v_pushes,
        'control', v_control,
        'tasks', v_tasks);
END
$$;

-- ---------------------------------------------------------------------------
-- VIP levels and the VIP manager's list
-- ---------------------------------------------------------------------------

-- The "VIP levels" tab (columns Level, Name, "From, $", "Reward, crystals"),
-- checked and ordered by level. Numbers may come as text: "1 000" and "1,000"
-- are 1000. A cell the levels cannot work with raises an error that names the
-- level and the column, and so does a level that needs no more money than the
-- one below it: a typo such as 50 for 500 would make a $50 payer Platinum.
CREATE OR REPLACE FUNCTION vip_levels_checked(p_levels jsonb)
RETURNS TABLE (level integer, name text, from_usd numeric, reward integer)
LANGUAGE plpgsql STABLE AS $$
DECLARE
    v_row        record;
    v_where      text;
    v_levels     integer[] := '{}';
    v_names      text[] := '{}';
    v_froms      numeric[] := '{}';
    v_rewards    integer[] := '{}';
    v_below      integer;
    v_below_from numeric;
BEGIN
    FOR v_row IN
        SELECT t.position,
               btrim(coalesce(t.cells ->> 'Level', '')) AS level_cell,
               btrim(coalesce(t.cells ->> 'Name', '')) AS name_cell,
               regexp_replace(coalesce(t.cells ->> 'From, $', ''),
                              '[[:space:]\u00a0,]', '', 'g') AS from_cell,
               regexp_replace(coalesce(t.cells ->> 'Reward, crystals', ''),
                              '[[:space:]\u00a0,]', '', 'g') AS reward_cell
        FROM jsonb_array_elements(p_levels) WITH ORDINALITY AS t(cells, position)
    LOOP
        CONTINUE WHEN v_row.level_cell || v_row.name_cell || v_row.from_cell
                      || v_row.reward_cell = '';  -- an empty row
        IF v_row.level_cell !~ '^\d{1,4}$' THEN
            RAISE EXCEPTION 'VIP levels tab, row %: "Level" is not a whole number', v_row.position;
        END IF;
        v_where := 'VIP levels tab, level ' || v_row.level_cell::integer;
        IF v_row.name_cell = '' THEN
            RAISE EXCEPTION '%: "Name" is empty', v_where;
        ELSIF v_row.from_cell !~ '^\d+(\.\d+)?$' THEN
            RAISE EXCEPTION '%: "From, $" is not a number', v_where;
        ELSIF v_row.reward_cell !~ '^\d{1,9}$' THEN
            RAISE EXCEPTION '%: "Reward, crystals" is not a whole number', v_where;
        ELSIF v_row.level_cell::integer = ANY (v_levels) THEN
            RAISE EXCEPTION '%: the level is in the tab twice', v_where;
        END IF;
        v_levels := v_levels || v_row.level_cell::integer;
        v_names := v_names || v_row.name_cell;
        v_froms := v_froms || v_row.from_cell::numeric;
        v_rewards := v_rewards || v_row.reward_cell::integer;
    END LOOP;
    IF cardinality(v_levels) = 0 THEN
        RAISE EXCEPTION 'VIP levels tab has no levels';
    END IF;

    FOR level, name, from_usd, reward IN
        SELECT * FROM unnest(v_levels, v_names, v_froms, v_rewards) ORDER BY 1
    LOOP
        IF from_usd <= v_below_from THEN
            RAISE EXCEPTION 'VIP levels tab, level %: "From, $" must be more than at level %',
                level, v_below;
        END IF;
        v_below := level;
        v_below_from := from_usd;
        RETURN NEXT;
    END LOOP;
END
$$;

-- The level a total of successful payments gives: the highest one whose
-- "From, $" it reaches, 0 below the first.
CREATE OR REPLACE FUNCTION vip_level_for(p_total numeric, p_levels jsonb) RETURNS integer
LANGUAGE sql STABLE AS $$
    SELECT coalesce(max(l.level), 0)
    FROM vip_levels_checked(p_levels) AS l
    WHERE l.from_usd <= p_total
$$;

-- A level for the texts: '4 Platinum'.
CREATE OR REPLACE FUNCTION vip_level_name(p_level integer, p_levels jsonb) RETURNS text
LANGUAGE sql STABLE AS $$
    SELECT l.level || ' ' || l.name FROM vip_levels_checked(p_levels) AS l WHERE l.level = p_level
$$;

-- The highest level: the players who reach it get the VIP manager.
CREATE OR REPLACE FUNCTION vip_top_level(p_levels jsonb) RETURNS integer
LANGUAGE sql STABLE AS $$
    SELECT max(l.level) FROM vip_levels_checked(p_levels) AS l
$$;

-- The crystals for a move up: the rewards of every level passed, so a jump
-- from 0 to 2 pays Bronze and Silver.
CREATE OR REPLACE FUNCTION vip_reward(p_old_level integer, p_new_level integer, p_levels jsonb)
RETURNS integer
LANGUAGE sql STABLE AS $$
    SELECT coalesce(sum(l.reward), 0)::integer
    FROM vip_levels_checked(p_levels) AS l
    WHERE l.level > p_old_level AND l.level <= p_new_level
$$;

-- A payment came in: the game's webhook, or the nightly check of missed
-- level-ups. The level is a function of all the player's successful payments,
-- so a payment reported twice, or after a later one, changes nothing the
-- second time. The player row is locked first and read with the lock: two
-- webhooks of one player run one after the other, and the second one sees the
-- level the first one wrote.
-- A level-up writes, in one transaction: the vip_history row with the rewards
-- of every level passed; the new level; the congratulation in the player's
-- language when vip_level_up is on (channel none when the player turned pushes
-- off; the 7-day limit of the campaigns does not apply); and, at the top
-- level, the VIP manager, who gets manager_text when the player is new to
-- their list.
CREATE OR REPLACE FUNCTION vip_after_payment(p_payment_id bigint, p_levels jsonb, p_campaigns jsonb,
                                             p_settings jsonb, p_at timestamptz DEFAULT now())
RETURNS jsonb
LANGUAGE plpgsql AS $$
DECLARE
    v_top     integer := vip_top_level(p_levels);  -- a mistake in the tab fails every call
    v_payment payments;
    v_player  players;
    v_total   numeric;
    v_level   integer;
    v_name    text;
    v_reward  integer;
    v_enabled boolean;
    v_push    boolean := false;
    v_new_vip boolean := false;
    v_manager text;
    v_text    text;
BEGIN
    SELECT * INTO v_payment FROM payments WHERE id = p_payment_id;
    IF NOT FOUND THEN
        RETURN jsonb_build_object('found', false, 'changed', false, 'payment_id', p_payment_id);
    END IF;
    SELECT * INTO v_player FROM players WHERE id = v_payment.player_id FOR UPDATE;
    IF v_payment.status <> 'success' THEN
        RETURN jsonb_build_object('found', true, 'changed', false, 'player_id', v_player.id,
                                  'level', v_player.vip_level,
                                  'reason', 'the payment is ' || v_payment.status);
    END IF;

    SELECT sum(amount_gross) INTO v_total
    FROM payments
    WHERE player_id = v_player.id AND status = 'success';
    v_level := vip_level_for(v_total, p_levels);
    IF v_level <= v_player.vip_level THEN  -- levels never go down
        RETURN jsonb_build_object('found', true, 'changed', false, 'player_id', v_player.id,
                                  'nickname', v_player.nickname, 'level', v_player.vip_level,
                                  'total', v_total);
    END IF;

    v_name := vip_level_name(v_level, p_levels);
    v_reward := vip_reward(v_player.vip_level, v_level, p_levels);
    INSERT INTO vip_history (player_id, changed_at, old_level, new_level, reward_crystals)
    VALUES (v_player.id, p_at, v_player.vip_level, v_level, v_reward);
    UPDATE players SET vip_level = v_level WHERE id = v_player.id;

    v_enabled := campaign_enabled(p_campaigns, 'vip_level_up');
    IF v_enabled THEN
        INSERT INTO player_messages (player_id, campaign, cycle_key, channel, language, body,
                                     is_control, created_at)
        VALUES (v_player.id, 'vip_level_up', 'level-' || v_level,
                CASE WHEN v_player.push_enabled THEN 'push' ELSE 'none' END,
                v_player.language,
                campaign_text(p_campaigns, 'vip_level_up', v_player.language,
                              jsonb_build_object('level', v_name, 'reward', v_reward)),
                false, p_at)
        ON CONFLICT (player_id, campaign, cycle_key) DO NOTHING;
        v_push := FOUND AND v_player.push_enabled;
    END IF;

    IF v_level >= v_top THEN
        v_manager := setting_text(p_settings, 'vip_manager');
        INSERT INTO vip_players (player_id, manager, assigned_at)
        VALUES (v_player.id, v_manager, p_at)
        ON CONFLICT (player_id) DO NOTHING;
        v_new_vip := FOUND;  -- a whale-at-risk task may have put them on the list already
    END IF;
    IF v_new_vip THEN
        v_text := concat_ws(E'\n',
            format('👑 New VIP · for %s (VIP manager)', v_manager),
            format('%s · %s · %s reached VIP %s: %s paid in all', v_player.nickname,
                   v_player.language, v_player.country, v_name, money_text(v_total)),
            format('Reward: %s crystals', v_reward) || CASE
                WHEN NOT v_enabled THEN ' (no push: the vip_level_up campaign is off)'
                WHEN NOT v_player.push_enabled THEN ' (no push: the player turned pushes off)'
                ELSE format(' and a congratulation push (%s)', v_player.language)
            END,
            format('Please say hello within %s.',
                   count_text(setting_number(p_settings, 'vip_contact_days')::integer, 'day', 'days')),
            'VIP players: ' || vip_tab_link());  -- NULL until the sheet is set up: no line
    END IF;

    RETURN jsonb_build_object(
        'found', true, 'changed', true, 'player_id', v_player.id, 'nickname', v_player.nickname,
        'old_level', v_player.vip_level, 'new_level', v_level, 'level_name', v_name,
        'reward', v_reward, 'total', v_total, 'push', v_push, 'new_vip', v_new_vip,
        'manager_text', v_text);
END
$$;

-- The nightly check: players whose level is below what their successful
-- payments give, because a webhook was lost. n8n passes payment_id, the
-- player's latest successful payment, to vip_after_payment().
CREATE OR REPLACE FUNCTION vip_missed_level_ups(p_levels jsonb)
RETURNS TABLE (player_id bigint, payment_id bigint, level integer, due_level integer)
LANGUAGE sql STABLE AS $$
    SELECT p.id, paid.latest, p.vip_level::integer, due.level
    FROM (SELECT pay.player_id, sum(pay.amount_gross) AS total,
                 (array_agg(pay.id ORDER BY pay.paid_at DESC, pay.id DESC))[1] AS latest
          FROM payments AS pay
          WHERE pay.status = 'success'
          GROUP BY pay.player_id) AS paid
    JOIN players AS p ON p.id = paid.player_id
    CROSS JOIN LATERAL (SELECT vip_level_for(paid.total, p_levels) AS level) AS due
    WHERE p.vip_level < due.level
    ORDER BY p.id
$$;

-- The "VIP players" tab: a row per player on the VIP manager's list, keyed by
-- the tab's headers in order (json keeps the order, jsonb would not). Money is
-- successful payments, before the store fee; the 30 days are
-- [p_at - 30 days, p_at), days of 24 hours whatever the session time zone.
-- Last contact and Notes are the manager's: vip_sync_contacts() brings them
-- in. Open task: a whale-at-risk task with no contact on or after its day.
CREATE OR REPLACE FUNCTION vip_players_rows(p_at timestamptz DEFAULT now()) RETURNS SETOF json
LANGUAGE sql STABLE AS $$
    SELECT json_build_object(
        'Player ID', p.id,
        'Nickname', p.nickname,
        'Language', p.language,
        'Country', p.country,
        'Level', p.vip_level,
        'Paid in all, $', paid.in_all,
        'Paid in 30 days, $', paid.in_30_days,
        'Last login', coalesce(studio_time(seen.last_login), ''),
        'Churn risk', coalesce(segment.churn_risk, ''),
        'Manager', v.manager,
        'VIP since', to_char(studio_date(v.assigned_at), 'YYYY-MM-DD'),
        'Last contact', coalesce(to_char(v.last_contact, 'YYYY-MM-DD'), ''),
        'Notes', v.notes,
        'Open task', CASE WHEN task.day IS NOT NULL
                               AND (v.last_contact IS NULL OR v.last_contact < task.day)
                          THEN 'Whale at risk since ' || to_char(task.day, 'YYYY-MM-DD')
                          ELSE '' END)
    FROM vip_players AS v
    JOIN players AS p ON p.id = v.player_id
    CROSS JOIN LATERAL (
        SELECT round(coalesce(sum(pay.amount_gross), 0), 2) AS in_all,
               round(coalesce(sum(pay.amount_gross) FILTER (
                   WHERE pay.paid_at >= p_at - 30 * interval '24 hours' AND pay.paid_at < p_at
               ), 0), 2) AS in_30_days
        FROM payments AS pay
        WHERE pay.player_id = v.player_id AND pay.status = 'success'
    ) AS paid
    CROSS JOIN LATERAL (
        SELECT max(s.started_at) AS last_login FROM sessions AS s WHERE s.player_id = v.player_id
    ) AS seen
    LEFT JOIN LATERAL (
        SELECT ps.churn_risk FROM player_segments AS ps
        WHERE ps.player_id = v.player_id
        ORDER BY ps.segment_date DESC
        LIMIT 1
    ) AS segment ON true
    CROSS JOIN LATERAL (
        SELECT max(studio_date(m.created_at)) AS day FROM player_messages AS m
        WHERE m.player_id = v.player_id AND m.campaign = 'whale_at_risk'
    ) AS task
    ORDER BY paid.in_all DESC, p.id
$$;

-- Bring the VIP manager's edits in the "VIP players" tab into the database:
--   [{"Player ID": 17, "Nickname": "GoldenCog7", "Last contact": "2026-12-20",
--     "Notes": "Prefers Telegram", ...}, ...]
-- A row counts only for a player on the list with the same nickname: after
-- `make backfill` the ids belong to other players, and the old rows are
-- ignored. Last contact is empty, 2026-12-20 (a time may follow), 20.12.2026,
-- or a number: a Sheets serial date, days since 1899-12-30. Anything else, a
-- day that does not exist (31.02.2026), or a day before 2000 or after 2099,
-- is not a date: the date is ignored, so a typo cannot clear or fake a
-- contact, and the old date comes back into the tab. Notes are taken as
-- written, also from a row whose date is ignored.
-- Returns {updated, ignored}: rows whose values changed, and rows or dates
-- that could not be taken (a row with a bad date and a new note is both).
-- A row with nothing new is neither.
CREATE OR REPLACE FUNCTION vip_sync_contacts(p_rows jsonb) RETURNS jsonb
LANGUAGE plpgsql AS $$
DECLARE
    v_row     jsonb;
    v_id      bigint;
    v_cell    text;
    v_contact date;
    v_is_date boolean;
    v_notes   text;
    v_count   integer;
    v_updated integer := 0;
    v_ignored integer := 0;
    v_unknown text;
BEGIN
    -- n8n leaves out the keys of empty cells, so a renamed or a new column
    -- would make every row look empty in "Notes" or "Last contact" and wipe
    -- the manager's edits. A column the tab does not have stops the sync with
    -- an error that names it, before the Night clears and rewrites the tab.
    SELECT k INTO v_unknown
    FROM jsonb_array_elements(p_rows) AS r, jsonb_object_keys(r) AS k
    WHERE k NOT IN ('Player ID', 'Nickname', 'Language', 'Country', 'Level',
                    'Paid in all, $', 'Paid in 30 days, $', 'Last login',
                    'Churn risk', 'Manager', 'VIP since', 'Last contact',
                    'Notes', 'Open task',
                    'row_number')  -- n8n adds the row's number in the sheet
    LIMIT 1;
    IF v_unknown IS NOT NULL THEN
        RAISE EXCEPTION 'VIP players tab: unknown column "%" (rename it back or move the data: the columns are fixed)',
            v_unknown;
    END IF;
    FOR v_row IN SELECT value FROM jsonb_array_elements(p_rows) LOOP
        v_id := CASE WHEN btrim(v_row ->> 'Player ID') ~ '^\d{1,18}$'
                     THEN btrim(v_row ->> 'Player ID')::bigint END;
        v_cell := btrim(coalesce(v_row ->> 'Last contact', ''));
        v_contact := NULL;
        v_is_date := true;
        BEGIN
            IF jsonb_typeof(v_row -> 'Last contact') = 'number' THEN
                v_contact := date '1899-12-30' + floor(v_cell::numeric)::integer;
            ELSIF v_cell ~ '^\d{4}-\d\d-\d\d([ T]|$)' THEN
                v_contact := to_date(left(v_cell, 10), 'YYYY-MM-DD');
            ELSIF v_cell ~ '^\d\d\.\d\d\.\d{4}( |$)' THEN
                v_contact := to_date(left(v_cell, 10), 'DD.MM.YYYY');
            ELSE
                v_is_date := v_cell = '';
            END IF;
        EXCEPTION WHEN data_exception THEN  -- 31.02.2026 and the like
            v_is_date := false;
        END;
        -- A date far from now is a typo, not a contact: 20122026 typed without
        -- dots is the serial number of a day in the year 56992.
        IF v_contact < date '2000-01-01' OR v_contact >= date '2100-01-01' THEN
            v_is_date := false;
        END IF;
        v_notes := coalesce(v_row ->> 'Notes', '');

        IF NOT EXISTS (
            SELECT 1 FROM vip_players AS v JOIN players AS p ON p.id = v.player_id
            WHERE v.player_id = v_id AND p.nickname = btrim(coalesce(v_row ->> 'Nickname', ''))
        ) THEN
            v_ignored := v_ignored + 1;
            CONTINUE;
        END IF;
        IF v_is_date THEN
            UPDATE vip_players SET last_contact = v_contact, notes = v_notes
            WHERE player_id = v_id
              AND (last_contact IS DISTINCT FROM v_contact OR notes <> v_notes);
        ELSE
            -- The date is not taken (the old one stays and comes back into the
            -- tab), but the manager's note in the same row is.
            v_ignored := v_ignored + 1;
            UPDATE vip_players SET notes = v_notes
            WHERE player_id = v_id AND notes <> v_notes;
        END IF;
        GET DIAGNOSTICS v_count = ROW_COUNT;
        v_updated := v_updated + v_count;
    END LOOP;
    RETURN jsonb_build_object('updated', v_updated, 'ignored', v_ignored);
END
$$;

-- New VIPs the manager has not contacted within vip_contact_days days: one
-- reminder each, mark_vip_reminded() records it. The text goes to the
-- player's manager on the list, who may not be today's vip_manager. Days are
-- 24 hours long, whatever the session time zone.
CREATE OR REPLACE FUNCTION vip_reminders_due(p_at timestamptz, p_settings jsonb)
RETURNS TABLE (player_id bigint, manager text, text text)
LANGUAGE sql STABLE AS $$
    SELECT v.player_id, v.manager,
           concat_ws(E'\n',
               format('⏰ VIP reminder · for %s (VIP manager)', v.manager),
               format('%s (VIP level %s) has had no contact for %s.', p.nickname, p.vip_level,
                      count_text(floor(extract(epoch FROM p_at - v.assigned_at) / 86400)::bigint,
                                 'day', 'days')),
               'VIP players: ' || vip_tab_link())  -- NULL until the sheet is set up: no line
    FROM vip_players AS v
    JOIN players AS p ON p.id = v.player_id
    WHERE v.last_contact IS NULL
      AND v.reminded_at IS NULL
      AND v.assigned_at <= p_at - setting_number(p_settings, 'vip_contact_days')::integer
                                  * interval '24 hours'
    ORDER BY v.player_id
$$;

-- Remember that the reminders went out; returns how many were marked. A
-- second mark changes nothing, so a retried run cannot move the date.
CREATE OR REPLACE FUNCTION mark_vip_reminded(p_player_ids bigint[], p_at timestamptz DEFAULT now())
RETURNS integer
LANGUAGE sql AS $$
    WITH marked AS (
        UPDATE vip_players SET reminded_at = p_at
        WHERE player_id = ANY (p_player_ids) AND reminded_at IS NULL
        RETURNING 1
    )
    SELECT count(*)::integer FROM marked
$$;

-- `make backfill`: the levels the history's payments give, with no messages
-- (the players got their rewards back then). For each player below that
-- level, every successful payment before p_at that lifted the level above the
-- one reached so far (starting at the stored level) becomes a vip_history row
-- at its paid_at. Players who reached the top level are on the VIP manager's
-- list from that payment on; a reminder that would have come before p_at is
-- taken as sent. A second call adds only new crossings. Returns
-- {players, level_ups, by_level: {"1": players at level 1 or above, ...},
-- vip_players}.
CREATE OR REPLACE FUNCTION vip_backfill(p_levels jsonb, p_settings jsonb, p_at timestamptz)
RETURNS jsonb
LANGUAGE plpgsql AS $$
DECLARE
    v_manager   text := setting_text(p_settings, 'vip_manager');
    v_days      interval := setting_number(p_settings, 'vip_contact_days')::integer
                            * interval '24 hours';
    v_top       integer := vip_top_level(p_levels);
    v_players   integer;
    v_level_ups integer;
    v_by_level  jsonb;
BEGIN
    WITH reached AS (  -- the level after each payment: the running total gives it
        SELECT r.player_id, r.id, r.paid_at, vip_level_for(r.total, p_levels) AS level
        FROM (SELECT pay.player_id, pay.id, pay.paid_at,
                     sum(pay.amount_gross) OVER (PARTITION BY pay.player_id
                                                 ORDER BY pay.paid_at, pay.id) AS total
              FROM payments AS pay
              WHERE pay.status = 'success' AND pay.paid_at < p_at) AS r
    ), steps AS (  -- and the level before it: the stored one, or what earlier payments gave
        SELECT x.player_id, x.paid_at, x.level AS new_level,
               greatest(p.vip_level, lag(x.level, 1, 0) OVER (PARTITION BY x.player_id
                                                              ORDER BY x.paid_at, x.id)) AS old_level
        FROM reached AS x
        JOIN players AS p ON p.id = x.player_id
    ), written AS (
        INSERT INTO vip_history (player_id, changed_at, old_level, new_level, reward_crystals)
        SELECT s.player_id, s.paid_at, s.old_level, s.new_level,
               vip_reward(s.old_level, s.new_level, p_levels)
        FROM steps AS s
        WHERE s.new_level > s.old_level
        RETURNING player_id, new_level
    ), raised AS (
        UPDATE players AS p SET vip_level = w.level
        FROM (SELECT player_id, max(new_level) AS level FROM written GROUP BY player_id) AS w
        WHERE p.id = w.player_id
        RETURNING p.id
    ), listed AS (
        INSERT INTO vip_players (player_id, manager, assigned_at, reminded_at)
        SELECT t.player_id, v_manager, t.assigned_at,
               CASE WHEN t.assigned_at + v_days <= p_at THEN t.assigned_at + v_days END
        FROM (SELECT x.player_id, min(x.paid_at) AS assigned_at
              FROM reached AS x
              WHERE x.level >= v_top
              GROUP BY x.player_id) AS t
        ON CONFLICT (player_id) DO NOTHING
    )
    SELECT (SELECT count(*) FROM raised), (SELECT count(*) FROM written)
    INTO v_players, v_level_ups;

    -- a new statement: it sees the levels written above
    SELECT jsonb_object_agg(l.level::text, (SELECT count(*) FROM players AS p
                                            WHERE p.vip_level >= l.level))
    INTO v_by_level
    FROM vip_levels_checked(p_levels) AS l;
    RETURN jsonb_build_object('players', v_players, 'level_ups', v_level_ups,
                              'by_level', v_by_level,
                              'vip_players', (SELECT count(*) FROM vip_players));
END
$$;
