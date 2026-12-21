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
