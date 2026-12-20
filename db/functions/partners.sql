-- Partners module: every rule the n8n workflows rely on.
-- n8n only calls these functions and moves data between services; the logic
-- lives here, next to the data, and is covered by tests (tests/test_partner_*).
-- simulator/db.py runs this file on every start, so each function is
-- CREATE OR REPLACE. Pure functions are IMMUTABLE; those that build JSON or
-- format dates are STABLE, because PostgreSQL's own JSON and date formatting is.

-- ===========================================================================
-- Links, nicknames, contacts, language
-- ===========================================================================

-- A link split into host and path. The host is lowercased and loses www., m.
-- and mobile. and its aliases (telegram.me -> t.me, twitter.com -> x.com). The
-- path keeps its case and loses the query, the fragment and trailing slashes:
--   'HTTPS://www.YouTube.com/@IronWolf/videos?si=1' -> ('youtube.com', '@IronWolf/videos')
-- The host is NULL when the text has no host with a dot, e.g. '@ironwolf'.
CREATE OR REPLACE FUNCTION url_parts(url text, OUT host text, OUT path text)
LANGUAGE plpgsql IMMUTABLE AS $$
DECLARE
    v_rest text := regexp_replace(btrim(url), '^(https?:)?//', '', 'i');
BEGIN
    v_rest := regexp_replace(v_rest, '[?#].*$', '');
    host := regexp_replace(lower(split_part(v_rest, '/', 1)), '^(www|m|mobile)\.', '');
    host := CASE host WHEN 'telegram.me' THEN 't.me' WHEN 'twitter.com' THEN 'x.com' ELSE host END;
    IF host !~ '^[^[:space:]./@]+(\.[^[:space:]./@]+)+$' THEN
        host := NULL;
    END IF;
    path := regexp_replace(substr(v_rest, strpos(v_rest || '/', '/') + 1), '/+$', '');
END
$$;

-- One key per channel, however the link was written:
--   'https://www.YouTube.com/@IronWolf/videos?si=1' -> 'youtube.com/@ironwolf'
--   'http://m.youtube.com/channel/UCAbC123'          -> 'youtube.com/channel/UCAbC123'
--   'https://twitch.tv/GearQueen#about'              -> 'twitch.tv/gearqueen'
--   'tiktok.com/@IronWolf/video/123'                 -> 'tiktok.com/@ironwolf'
--   'x.com/RavenRO/status/123'                       -> 'x.com/ravenro'
--   't.me/s/BaronPlays'                              -> 't.me/baronplays'
-- A link to one video, post or clip gives the key of its channel where its
-- path names one, as above. On t.me, instagram.com, x.com and twitch.tv only
-- the known shapes of a link to an account count, listed below one block per
-- site: x.com/<user>/status/<id>, twitch.tv/<user>/videos and the like. <user>
-- must look like a username of the site and must not be a page of the site
-- (x.com/home). Any other path names no account: a key such as t.me/c
-- (private chats) would be shared by everyone who sends such a link.
-- Other sites keep host/path, but only for a link without a query or a
-- fragment: the part that names the creator may be there.
-- NULL when there is no link, or the link names no channel or account: a video
-- alone (youtu.be/..., tiktok.com/t/...), a post or a reel on Instagram, an
-- invite, a page of the site, a bare platform address. Without a key the
-- nickname and the contact still find the creator: a missed merge costs a
-- second partner, a wrong key merges two creators.
CREATE OR REPLACE FUNCTION normalize_channel_url(url text) RETURNS text
LANGUAGE plpgsql IMMUTABLE AS $$
DECLARE
    v_host     text;
    v_path     text;
    v_part     text[];
    v_first    text;    -- the first segment of the path, lowercased; '' when none
    -- t.me, instagram.com, x.com and twitch.tv:
    v_shape    text;    -- the shape of a username on the site,
    v_pages    text[];  -- the pages of the site at its root, which are no account,
    v_links    text[];  -- the paths of a link to an account, <user> in the group
    v_link     text;
    v_account  text;
BEGIN
    SELECT p.host, p.path INTO v_host, v_path FROM url_parts(url) AS p;
    v_first := lower(split_part(v_path, '/', 1));
    IF v_host IS NULL THEN
        RETURN NULL;
    ELSIF v_host IN ('youtu.be', 'vm.tiktok.com', 'vt.tiktok.com', 'clips.twitch.tv') THEN
        RETURN NULL;  -- short links to one video or clip
    ELSIF v_host = 'youtube.com' THEN
        -- Only the part that names the channel; tabs like /videos or /about go.
        -- Channel ids (channel/UC...) are case-sensitive, handles and names are not.
        v_part := regexp_match(v_path, '^(?:(@[^/]+)|(channel|c|user)/([^/]+))', 'i');
        RETURN CASE
            WHEN v_part IS NULL THEN NULL
            WHEN v_part[1] IS NOT NULL THEN 'youtube.com/' || lower(v_part[1])
            WHEN lower(v_part[2]) = 'channel' THEN 'youtube.com/channel/' || v_part[3]
            ELSE 'youtube.com/' || lower(v_part[2] || '/' || v_part[3])
        END;
    ELSIF v_host = 'tiktok.com' THEN
        -- tiktok.com/@handle/video/<id> is a video of @handle; t/, embed/,
        -- music/ and the like name no account.
        RETURN CASE WHEN v_first ~ '^@.' THEN 'tiktok.com/' || v_first END;
    ELSIF v_host = 't.me' THEN
        -- a channel, one of its posts, its web view (s/), its boost page
        v_shape := '^[a-z][a-z0-9_]{4,31}$';
        v_pages := ARRAY['joinchat', 'addstickers', 'addemoji', 'addlist', 'addtheme',
                         'share', 'proxy', 'socks', 'login', 'setlanguage', 'confirmphone',
                         'invoice', 'giftcode', 'contact', 's', 'boost'];
        v_links := ARRAY['^([^/]+)$', '^([^/]+)/[0-9]+$', '^s/([^/]+)$',
                         '^s/([^/]+)/[0-9]+$', '^boost/([^/]+)$'];
    ELSIF v_host = 'instagram.com' THEN
        -- an account, its tabs, its stories; not a post, a reel or a highlight
        v_shape := '^[a-z0-9._]{1,30}$';
        v_pages := ARRAY['p', 'reel', 'reels', 'tv', 'stories', 'highlights', 'explore',
                         'accounts', 'share', 's', 'direct', 'about', 'developer', 'legal',
                         'web', 'challenge', 'emails', 'session', 'privacy', 'terms', 'help',
                         'api', 'oauth', '_u', 'invites'];
        v_links := ARRAY['^([^/]+)$', '^([^/]+)/(?:reels|tagged|guides)$',
                         '^stories/([^/]+)$', '^stories/([^/]+)/[0-9]+$', '^_u/([^/]+)$'];
    ELSIF v_host = 'x.com' THEN
        -- an account, one of its posts (and its photos), its tabs
        v_shape := '^[a-z0-9_]{1,15}$';
        v_pages := ARRAY['i', 'home', 'search', 'hashtag', 'intent', 'share', 'explore',
                         'messages', 'notifications', 'settings', 'compose', 'login',
                         'logout', 'signup', 'tos', 'privacy', 'about', 'jobs', 'download',
                         'premium', 'verified', 'communities', 'lists', 'bookmarks',
                         'topics', 'en'];
        v_links := ARRAY['^([^/]+)$', '^([^/]+)/status/[0-9]+(?:/.*)?$',
                         '^([^/]+)/(?:with_replies|media|likes|highlights|articles'
                         '|followers|following|verified_followers)$'];
    ELSIF v_host = 'twitch.tv' THEN
        -- a channel, its tabs, one of its clips, its subscription page
        v_shape := '^[a-z0-9_]{4,25}$';
        v_pages := ARRAY['videos', 'clip', 'directory', 'search', 'settings', 'downloads',
                         'jobs', 'turbo', 'subscriptions', 'inventory', 'wallet', 'drops',
                         'friends', 'messages', 'prime', 'store', 'products', 'team',
                         'popout', 'moderator', 'broadcast', 'subs', 'embed', 'p'];
        v_links := ARRAY['^([^/]+)$', '^([^/]+)/(?:videos|clips|about|schedule|collections)$',
                         '^([^/]+)/clip/[^/]+$', '^subs/([^/]+)$'];
    ELSIF url ~ '[?#]' THEN
        -- Another site may name the creator in the query or the fragment
        -- (facebook.com/profile.php?id=...), which url_parts drops: no key.
        RETURN NULL;
    ELSIF v_path = '' THEN
        RETURN v_host;
    ELSE
        RETURN v_host || '/' || lower(v_path);
    END IF;
    FOREACH v_link IN ARRAY v_links LOOP
        -- Creators write x.com/@RavenRO for x.com/RavenRO; these sites have no @ in links.
        v_account := regexp_replace((regexp_match(lower(v_path), v_link))[1], '^@', '');
        IF v_account ~ v_shape AND v_account <> ALL (v_pages) THEN
            RETURN v_host || '/' || v_account;
        END IF;
    END LOOP;
    RETURN NULL;
END
$$;

-- The platform a link points to: 'youtube', 'twitch', 'tiktok', 'instagram',
-- 'telegram' (t.me) or 'other'. Short links to one video or clip count too.
-- NULL when there is no link.
CREATE OR REPLACE FUNCTION platform_from_url(url text) RETURNS text
LANGUAGE sql IMMUTABLE AS $$
    SELECT CASE
        WHEN p.host IS NULL THEN NULL
        WHEN p.host IN ('youtube.com', 'youtu.be') THEN 'youtube'
        WHEN p.host IN ('twitch.tv', 'clips.twitch.tv') THEN 'twitch'
        WHEN p.host IN ('tiktok.com', 'vm.tiktok.com', 'vt.tiktok.com') THEN 'tiktok'
        WHEN p.host = 'instagram.com' THEN 'instagram'
        WHEN p.host = 't.me' THEN 'telegram'
        ELSE 'other'
    END
    FROM url_parts(url) AS p
$$;

-- The creator's handle in a link, as written:
--   'https://www.youtube.com/@IronWolf/videos' -> 'IronWolf',
--   'x.com/RavenRO/status/1' -> 'RavenRO', 't.me/s/BaronPlays' -> 'BaronPlays'.
-- On t.me, instagram.com, x.com and twitch.tv it is the account that the key of
-- normalize_channel_url() names, so the two always agree: a link without a key
-- has no handle there. NULL also when the link holds no handle (a YouTube
-- channel id, a post, a personal site). The handle becomes the nickname that
-- duplicates are searched by.
CREATE OR REPLACE FUNCTION handle_from_url(url text) RETURNS text
LANGUAGE sql IMMUTABLE AS $$
    SELECT CASE
        WHEN p.host IN ('t.me', 'instagram.com', 'x.com', 'twitch.tv') THEN (
            -- the segment that the key names, as the link writes it, without an @
            SELECT regexp_replace(s.segment, '^@', '')
            FROM unnest(string_to_array(p.path, '/')) WITH ORDINALITY AS s(segment, n)
            WHERE lower(regexp_replace(s.segment, '^@', ''))
                  = split_part(normalize_channel_url(url), '/', 2)
            ORDER BY s.n
            LIMIT 1)
        ELSE (regexp_match(p.path, CASE
            WHEN p.host = 'youtube.com' THEN '^(?:@|(?:c|user)/)([^/]+)'
            WHEN p.host = 'tiktok.com' THEN '^@([^/]+)'
        END, 'i'))[1]
    END
    FROM url_parts(url) AS p
$$;

-- '@Iron Wolf ' -> 'ironwolf'. NULL when blank.
CREATE OR REPLACE FUNCTION normalize_nickname(nickname text) RETURNS text
LANGUAGE sql IMMUTABLE AS $$
    SELECT nullif(regexp_replace(lower(btrim(nickname)), '^@|[[:space:]]+', '', 'g'), '')
$$;

-- 'Iron.Wolf@Example.com' -> 'iron.wolf@example.com', '@BaronPlays' -> '@baronplays'.
-- NULL when blank.
CREATE OR REPLACE FUNCTION normalize_contact(contact text) RETURNS text
LANGUAGE sql IMMUTABLE AS $$
    SELECT nullif(lower(btrim(contact)), '')
$$;

-- The language of a message: 'ru' for Cyrillic; 'ro' for Romanian diacritics,
-- or for at least two common Romanian words typed without them; otherwise 'en'.
-- NULL when there is no text.
CREATE OR REPLACE FUNCTION detect_language(body text) RETURNS text
LANGUAGE sql IMMUTABLE AS $$
    SELECT CASE
        WHEN btrim(coalesce(body, '')) = '' THEN NULL
        WHEN body ~ '[А-яЁё]' THEN 'ru'
        WHEN lower(body) ~ '[ăâîșțşţ]' THEN 'ro'
        WHEN (SELECT count(*)
              FROM unnest(ARRAY['și', 'pentru', 'abonați', 'abonati', 'canal', 'colaborare',
                                'salut', 'bună', 'buna', 'urmăritori']) AS word
              WHERE lower(body) ~ ('\m' || word || '\M')) >= 2 THEN 'ro'
        ELSE 'en'
    END
$$;

-- ===========================================================================
-- Audience size
-- ===========================================================================

-- How people write an amount, as a regular expression with two groups: the
-- number ('120 000', '45.000', '1.2', '1,2', '120') and an optional multiplier:
-- thousands ('k', 'к', 'тыс', 'mii', 'thousand') or millions ('m', 'mln',
-- 'млн', 'million', 'миллиона', 'milioane'). Romanian puts 'de' before the
-- multiplier from 20 on: '45 de mii'. Expects lowercase text.
CREATE OR REPLACE FUNCTION amount_pattern() RETURNS text
LANGUAGE sql IMMUTABLE AS $$
    SELECT '(\d{1,3}(?:[ \u00a0\u202f.,]\d{3})+|\d+(?:[.,]\d+)?)'
        || '(?:\s*(?:de\s+)?(k|к|тыс[[:alpha:]]*|mii|thousands?'
        || '|m|mln|млн|million[[:alpha:]]*|миллион[[:alpha:]]*|milio[[:alpha:]]*)'
        || '(?![[:alpha:]]))?'
$$;

-- The two groups of amount_pattern() as a number. Before a multiplier a single
-- point or comma is a decimal mark ('1.2' + 'm' -> 1200000, '1,2' + 'миллиона'
-- -> 1200000). Any other separators group thousands ('45.000' -> 45000,
-- '1 200' + 'тыс' -> 1200000). NULL above two billion.
CREATE OR REPLACE FUNCTION parse_amount(number_text text, multiplier text) RETURNS integer
LANGUAGE plpgsql IMMUTABLE AS $$
DECLARE
    v_value numeric;
BEGIN
    IF multiplier IS NOT NULL AND number_text ~ '^\d+[.,]\d+$' THEN
        v_value := replace(number_text, ',', '.')::numeric;
    ELSE
        v_value := regexp_replace(number_text, '[^0-9]', '', 'g')::numeric;
    END IF;
    v_value := v_value * CASE
        WHEN multiplier IS NULL THEN 1
        WHEN multiplier IN ('m', 'mln', 'млн') OR multiplier ~ '^(million|миллион|milio)'
            THEN 1000000
        ELSE 1000
    END;
    RETURN CASE WHEN v_value <= 2000000000 THEN round(v_value)::integer END;
END
$$;

-- The audience size written next to a word for subscribers or followers in
-- ru, ro or en: '120k subscribers', '45.000 de abonați', 'Подписчиков: 15 тыс.'
-- Up to two words may sit between the number and the word.
CREATE OR REPLACE FUNCTION audience_from_text(body text) RETURNS integer
LANGUAGE plpgsql IMMUTABLE AS $$
DECLARE
    v_text text := lower(body);
    v_word text := '(?:subscribers?|subs|followers?|подписчик[[:alpha:]]*|фол+овер[[:alpha:]]*'
                   '|abona[țţt][[:alpha:]]*|urm[ăa]ritori[[:alpha:]]*)';
    v_match text[];
BEGIN
    -- the number first: '120k subscribers', '45.000 de abonați'
    v_match := regexp_match(v_text, '\m' || amount_pattern()
                            || '\+?\.?\s+(?:[[:alpha:]]+\s+){0,2}' || v_word);
    IF v_match IS NULL THEN
        -- the word first: 'subscribers: 120k'
        v_match := regexp_match(v_text, v_word || '[[:space:]:—–-]*' || amount_pattern());
    END IF;
    RETURN parse_amount(v_match[1], v_match[2]);
END
$$;

-- An audience size from JSON: a whole number from 0, or text like '120000',
-- '120 000' or '120k'. NULL for anything else.
CREATE OR REPLACE FUNCTION clean_audience(value jsonb) RETURNS integer
LANGUAGE plpgsql IMMUTABLE AS $$
DECLARE
    v_match text[];
BEGIN
    IF jsonb_typeof(value) = 'number' THEN
        RETURN CASE WHEN value::numeric BETWEEN 0 AND 2000000000
                         AND value::numeric = trunc(value::numeric)
                    THEN value::numeric::integer END;
    ELSIF jsonb_typeof(value) = 'string' THEN
        v_match := regexp_match(lower(btrim(value #>> '{}')), '^' || amount_pattern() || '$');
        RETURN parse_amount(v_match[1], v_match[2]);
    END IF;
    RETURN NULL;
END
$$;

-- ===========================================================================
-- Cleaning: the same rules for a form and for an AI answer
-- ===========================================================================

-- Trimmed text; NULL when blank.
CREATE OR REPLACE FUNCTION clean_text(value text) RETURNS text
LANGUAGE sql IMMUTABLE AS $$
    SELECT nullif(btrim(value), '')
$$;

-- One of the platforms in the CRM; any other given value is 'other'.
CREATE OR REPLACE FUNCTION clean_platform(value text) RETURNS text
LANGUAGE sql IMMUTABLE AS $$
    SELECT CASE
        WHEN clean_text(value) IS NULL THEN NULL
        WHEN lower(btrim(value)) IN ('youtube', 'twitch', 'tiktok', 'instagram', 'telegram')
            THEN lower(btrim(value))
        ELSE 'other'
    END
$$;

-- A link must have a dot and no spaces.
CREATE OR REPLACE FUNCTION clean_url(value text) RETURNS text
LANGUAGE sql IMMUTABLE AS $$
    SELECT CASE WHEN btrim(value) ~ '^[^[:space:]]+\.[^[:space:]]+$' THEN btrim(value) END
$$;

-- 'ru', 'ro', 'en' or 'other'.
CREATE OR REPLACE FUNCTION clean_language(value text) RETURNS text
LANGUAGE sql IMMUTABLE AS $$
    SELECT CASE WHEN lower(btrim(value)) IN ('ru', 'ro', 'en', 'other') THEN lower(btrim(value)) END
$$;

-- A two-letter country code: 'md' -> 'MD'.
CREATE OR REPLACE FUNCTION clean_country(value text) RETURNS text
LANGUAGE sql IMMUTABLE AS $$
    SELECT CASE WHEN upper(btrim(value)) ~ '^[A-Z]{2}$' THEN upper(btrim(value)) END
$$;

-- ===========================================================================
-- Fields of an application
-- ===========================================================================

-- What plain rules can find in a free-text application: the first channel
-- link, its platform and handle, the first email or @handle, the audience
-- size and the message language. The audience language, country and the
-- offer need understanding of the text, so they stay NULL (the AI fills them).
CREATE OR REPLACE FUNCTION extract_basic_fields(body text) RETURNS jsonb
LANGUAGE plpgsql STABLE AS $$
DECLARE
    v_text text := coalesce(body, '');
    v_link text;
    v_contact text;
BEGIN
    -- A link to a known platform, with or without https://, else any http(s) link.
    -- The look-behind keeps emails and longer domains out: an address at x.com
    -- is no link, nor is the t.me inside about.me.
    -- The look-ahead ends the domain, so x.company, t.messages or
    -- instagram.community give no link.
    v_link := coalesce(
        (regexp_match(v_text, '(?<![[:alnum:]@./-])(?:https?://)?(?:(?:www|m|mobile)\.)?'
            '(?:youtube\.com|youtu\.be|twitch\.tv|tiktok\.com|instagram\.com|t\.me'
            '|telegram\.me|x\.com|twitter\.com)(?![[:alnum:]-])(?:/[^[:space:]]*)?', 'i'))[1],
        (regexp_match(v_text, 'https?://[^[:space:]]+', 'i'))[1]);
    -- The end of a sentence is not part of the link.
    v_link := regexp_replace(v_link, '[.,;:!?)»"'']+$', '');
    -- The first email, else the first @handle that is not inside a link.
    v_contact := coalesce(
        (regexp_match(v_text, '[[:alnum:]._%+-]+@[[:alnum:].-]+\.[[:alpha:]]{2,}'))[1],
        (regexp_match(v_text, '(?:^|[[:space:](,;:])(@[[:alnum:]_](?:[[:alnum:]_.]*[[:alnum:]_])?)'))[1]);
    RETURN jsonb_build_object(
        'nickname', handle_from_url(v_link),
        'platform', platform_from_url(v_link),
        'channel_url', v_link,
        'contact', v_contact,
        'audience_size', audience_from_text(v_text),
        'audience_language', NULL,
        'audience_country', NULL,
        'offer', NULL,
        'message_language', detect_language(body));
END
$$;

-- The fields of one inbox row before any AI, plus a flag:
--   form: the form fields, cleaned; flag 'manual_review' only when neither the
--         link nor the nickname was given;
--   telegram, discord, email: extract_basic_fields() of the text, the sender
--         as the contact when the text has none, and flag 'manual_review'.
CREATE OR REPLACE FUNCTION fields_from_inbox(p_inbox_id bigint) RETURNS jsonb
LANGUAGE plpgsql STABLE AS $$
DECLARE
    v_inbox partner_inbox;
    v_form jsonb;
    v_fields jsonb;
    v_sender text;
BEGIN
    SELECT * INTO v_inbox FROM partner_inbox WHERE id = p_inbox_id;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'partner_inbox row % does not exist', p_inbox_id;
    END IF;
    v_form := v_inbox.form_fields;
    IF v_inbox.channel = 'form' THEN
        v_fields := jsonb_build_object(
            'nickname', clean_text(v_form->>'nickname'),
            'platform', coalesce(clean_platform(v_form->>'platform'),
                                 platform_from_url(clean_url(v_form->>'channel_url'))),
            'channel_url', clean_url(v_form->>'channel_url'),
            'contact', clean_text(v_form->>'email'),
            'audience_size', clean_audience(v_form->'audience_size'),
            'audience_language', clean_language(v_form->>'audience_language'),
            'audience_country', clean_country(v_form->>'country'),
            'offer', clean_text(v_form->>'offer'),
            'message_language', detect_language(coalesce(clean_text(v_inbox.raw_text),
                                                         v_form->>'offer')));
        RETURN v_fields || jsonb_build_object('flag', CASE
            WHEN v_fields->>'channel_url' IS NULL AND v_fields->>'nickname' IS NULL
            THEN 'manual_review' END);
    END IF;
    -- Who sent the message, from the channel's own data. A Telegram user is named
    -- by the @username, or by the chat number when there is none: a display name
    -- is free text, and anyone may take a name that is someone else's username.
    v_sender := CASE v_inbox.channel
        WHEN 'email' THEN (regexp_match(v_form->>'from', '[^[:space:]<>"]+@[^[:space:]<>"]+'))[1]
        WHEN 'telegram' THEN coalesce(
            '@' || substring(btrim(v_form->>'telegram_user') FROM '^@?([A-Za-z0-9_]+)$'),
            'tg:' || substring(btrim(v_form->>'telegram_chat_id') FROM '^-?[0-9]+$'))
        WHEN 'discord' THEN clean_text(v_form->>'discord_user')
    END;
    v_fields := extract_basic_fields(v_inbox.raw_text);
    RETURN v_fields || jsonb_build_object(
        'contact', coalesce(v_fields->>'contact', v_sender),
        'flag', 'manual_review');
END
$$;

-- The AI answer, cleaned by the same rules as a form. NULL when the answer is
-- unusable: not a JSON object, or nothing is left after cleaning.
CREATE OR REPLACE FUNCTION validate_ai_fields(p_ai jsonb) RETURNS jsonb
LANGUAGE plpgsql STABLE AS $$
DECLARE
    v_fields jsonb;
BEGIN
    IF jsonb_typeof(p_ai) IS DISTINCT FROM 'object' THEN
        RETURN NULL;
    END IF;
    v_fields := jsonb_build_object(
        'nickname', clean_text(p_ai->>'nickname'),
        'platform', clean_platform(p_ai->>'platform'),
        'channel_url', clean_url(p_ai->>'channel_url'),
        'contact', clean_text(p_ai->>'contact'),
        'audience_size', clean_audience(p_ai->'audience_size'),
        'audience_language', clean_language(p_ai->>'audience_language'),
        'audience_country', clean_country(p_ai->>'audience_country'),
        'offer', clean_text(p_ai->>'offer'));
    RETURN CASE WHEN jsonb_strip_nulls(v_fields) = '{}' THEN NULL ELSE v_fields END;
END
$$;

-- Rules and AI together: AI values win where they are not NULL, the message
-- language stays from the rules. The flag drops, unless the link and the
-- nickname are both still unknown. Without an AI answer: the rules as they are.
CREATE OR REPLACE FUNCTION merge_extracted(p_rules jsonb, p_ai jsonb) RETURNS jsonb
LANGUAGE sql STABLE AS $$
    SELECT CASE
        WHEN p_ai IS NULL THEN p_rules
        ELSE merged || jsonb_build_object('flag', CASE
            WHEN merged->>'channel_url' IS NULL AND merged->>'nickname' IS NULL
            THEN 'manual_review' END)
    END
    FROM (SELECT p_rules || jsonb_strip_nulls(p_ai - 'message_language' - 'flag') AS merged) AS m
$$;

-- ===========================================================================
-- The inbox queue and registration
-- ===========================================================================

-- Take up to p_limit applications to process, oldest first:
--   new ones;
--   failed ones after a pause of `attempts` minutes, at most 10 attempts;
--   'processing' ones claimed over 10 minutes ago: their run died halfway.
-- SKIP LOCKED lets two dispatchers run at once without taking the same row.
CREATE OR REPLACE FUNCTION claim_inbox(p_limit integer DEFAULT 10) RETURNS SETOF partner_inbox
LANGUAGE sql AS $$
    WITH due AS (
        SELECT id FROM partner_inbox
        WHERE status = 'new'
           OR (status = 'failed' AND attempts < 10
               AND claimed_at < now() - attempts * interval '1 minute')
           OR (status = 'processing' AND claimed_at < now() - interval '10 minutes')
        ORDER BY id
        LIMIT p_limit
        FOR UPDATE SKIP LOCKED
    ), claimed AS (
        UPDATE partner_inbox AS i
        SET status = 'processing', attempts = i.attempts + 1, claimed_at = now()
        FROM due
        WHERE i.id = due.id
        RETURNING i.*
    )
    SELECT * FROM claimed ORDER BY id
$$;

-- Renew the claims of a batch before Process works on one of its applications:
-- claimed_at becomes now for this application and the ones after it. A batch
-- is processed one application at a time, and Claude alone may wait 3 x 60 s
-- for one, so a batch can outlast the 10 minutes after which claim_inbox takes
-- a claim back. A run that dies stops renewing, so its applications are taken
-- again 10 minutes after the last renewal. Two kinds of rows keep their claim:
--   lower ids: the batch runs in id order, so they are done. A failed one waits
--   for the dispatcher, which finds the failed step by its claim time;
--   claims of another run (another claimed_at): a dead run's applications are
--   left for claim_inbox to take back.
-- Returns how many claims were renewed.
CREATE OR REPLACE FUNCTION renew_inbox_claims(p_inbox_id bigint) RETURNS integer
LANGUAGE sql AS $$
    WITH renewed AS (
        UPDATE partner_inbox SET claimed_at = now()
        WHERE status = 'processing' AND id >= p_inbox_id
          AND claimed_at = (SELECT claimed_at FROM partner_inbox WHERE id = p_inbox_id)
        RETURNING 1
    )
    SELECT count(*)::integer FROM renewed
$$;

-- What register_application() returns.
CREATE OR REPLACE FUNCTION application_result(p_partner partners, p_is_repeat boolean,
                                              p_already_registered boolean) RETURNS jsonb
LANGUAGE sql STABLE AS $$
    SELECT jsonb_build_object(
        'partner_id', p_partner.id,
        'is_repeat', p_is_repeat,
        'already_registered', p_already_registered,
        'applications_count', p_partner.applications_count,
        'channels', to_jsonb(p_partner.channels))
$$;

-- Register one application: find the creator among the partners or add them.
-- Duplicates are searched by the channel link, then by the nickname on the same
-- known platform when one side has no link and one partner alone has that
-- nickname, then by the contact. A repeat adds the channel, the text and the
-- fields the partner was missing; it never overwrites what is there.
-- Safe to call again for the same inbox row: it changes nothing the second time.
CREATE OR REPLACE FUNCTION register_application(p_inbox_id bigint, p_fields jsonb) RETURNS jsonb
LANGUAGE plpgsql AS $$
DECLARE
    v_inbox        partner_inbox;
    v_partner      partners;
    v_url          text := clean_text(p_fields->>'channel_url');
    v_channel_key  text := normalize_channel_url(v_url);
    v_nickname     text := coalesce(clean_text(p_fields->>'nickname'), handle_from_url(v_url));
    v_nickname_key text := normalize_nickname(v_nickname);
    v_contact      text := clean_text(p_fields->>'contact');
    v_contact_key  text := normalize_contact(v_contact);
    v_platform     text := coalesce(clean_text(p_fields->>'platform'), platform_from_url(v_url), 'other');
    v_entry        text;
    v_is_repeat    boolean;
    v_take_channel boolean;
BEGIN
    -- One registration at a time: two applications of one creator arriving
    -- together must not both decide that the creator is new.
    PERFORM pg_advisory_xact_lock(hashtext('register_application'));

    SELECT * INTO v_inbox FROM partner_inbox WHERE id = p_inbox_id;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'partner_inbox row % does not exist', p_inbox_id;
    END IF;
    IF v_inbox.partner_id IS NOT NULL THEN
        SELECT * INTO v_partner FROM partners WHERE id = v_inbox.partner_id;
        RETURN application_result(v_partner, v_inbox.is_repeat, true);
    END IF;

    -- '[discord · 2026-12-19 10:01] Hi! ...' in studio time
    v_entry := rtrim(format('[%s · %s] %s', v_inbox.channel,
        to_char(v_inbox.received_at AT TIME ZONE 'Europe/Chisinau', 'YYYY-MM-DD HH24:MI'),
        v_inbox.raw_text));

    SELECT * INTO v_partner FROM partners WHERE channel_key = v_channel_key;
    -- Two different channel links are two creators, however alike their names:
    -- the nickname counts only when the application or the partner has no key.
    -- And only when one partner fits: of several namesakes, nobody can tell
    -- which one wrote, so the contact decides, or the creator is new.
    IF v_partner.id IS NULL AND v_nickname_key IS NOT NULL AND v_platform <> 'other' THEN
        SELECT * INTO v_partner FROM partners
        WHERE id = (SELECT min(id) FROM partners
                    WHERE nickname_key = v_nickname_key AND platform = v_platform
                      AND (v_channel_key IS NULL OR channel_key IS NULL)
                    HAVING count(*) = 1);
    END IF;
    IF v_partner.id IS NULL AND v_contact_key IS NOT NULL THEN
        SELECT * INTO v_partner FROM partners
        WHERE contact_key = v_contact_key
        ORDER BY id LIMIT 1;
    END IF;
    v_is_repeat := v_partner.id IS NOT NULL;

    IF v_is_repeat THEN
        -- The link becomes the key only if the partner has none and nobody else holds it.
        v_take_channel := v_partner.channel_key IS NULL AND v_channel_key IS NOT NULL
            AND NOT EXISTS (SELECT 1 FROM partners WHERE channel_key = v_channel_key);
        UPDATE partners SET
            -- a nickname made up from the contact gives way to a real one
            nickname = CASE WHEN nickname_key IS NULL AND v_nickname_key IS NOT NULL
                            THEN v_nickname ELSE nickname END,
            nickname_key = coalesce(nickname_key, v_nickname_key),
            platform = CASE WHEN platform = 'other' THEN v_platform ELSE platform END,
            channel_url = CASE WHEN v_take_channel THEN v_url ELSE coalesce(channel_url, v_url) END,
            channel_key = CASE WHEN v_take_channel THEN v_channel_key ELSE channel_key END,
            contact = coalesce(contact, v_contact),
            contact_key = coalesce(contact_key, v_contact_key),
            audience_size = coalesce(audience_size, (p_fields->>'audience_size')::integer),
            audience_language = coalesce(audience_language, p_fields->>'audience_language'),
            audience_country = coalesce(audience_country, p_fields->>'audience_country'),
            offer = coalesce(offer, p_fields->>'offer'),
            message_language = coalesce(message_language, p_fields->>'message_language'),
            channels = CASE WHEN v_inbox.channel = ANY (channels) THEN channels
                            ELSE channels || v_inbox.channel END,
            applications_count = applications_count + 1,
            texts = texts || E'\n\n' || v_entry,
            first_application_at = least(first_application_at, v_inbox.received_at),
            last_application_at = greatest(last_application_at, v_inbox.received_at),
            updated_at = now()
        WHERE id = v_partner.id
        RETURNING * INTO v_partner;
    ELSE
        INSERT INTO partners (
            nickname, nickname_key, platform, channel_url, channel_key, contact, contact_key,
            audience_size, audience_language, audience_country, offer, message_language,
            channels, applications_count, texts, flag, first_application_at, last_application_at)
        VALUES (
            -- no nickname: the name part of the contact, else a placeholder
            coalesce(v_nickname, nullif(split_part(ltrim(v_contact, '@'), '@', 1), ''),
                     'unknown-' || p_inbox_id),
            v_nickname_key, v_platform, v_url, v_channel_key, v_contact, v_contact_key,
            (p_fields->>'audience_size')::integer, p_fields->>'audience_language',
            p_fields->>'audience_country', p_fields->>'offer', p_fields->>'message_language',
            ARRAY[v_inbox.channel], 1, v_entry, p_fields->>'flag',
            v_inbox.received_at, v_inbox.received_at)
        RETURNING * INTO v_partner;
    END IF;

    UPDATE partner_inbox SET partner_id = v_partner.id, is_repeat = v_is_repeat
    WHERE id = p_inbox_id;
    RETURN application_result(v_partner, v_is_repeat, false);
END
$$;

-- Close one inbox row: 'processed', or 'failed' with the error; a failed row
-- is claimed again later (see claim_inbox). A blank error counts as success.
CREATE OR REPLACE FUNCTION finish_inbox(p_inbox_id bigint, p_error text DEFAULT NULL)
RETURNS partner_inbox
LANGUAGE sql AS $$
    UPDATE partner_inbox SET
        status = CASE WHEN clean_text(p_error) IS NULL THEN 'processed' ELSE 'failed' END,
        processed_at = CASE WHEN clean_text(p_error) IS NULL THEN now() ELSE processed_at END,
        error = clean_text(p_error)
    WHERE id = p_inbox_id
    RETURNING *
$$;

-- True only the first time: the admin gets one alert per application.
CREATE OR REPLACE FUNCTION mark_inbox_alerted(p_inbox_id bigint) RETURNS boolean
LANGUAGE sql AS $$
    WITH marked AS (
        UPDATE partner_inbox SET alerted_at = now()
        WHERE id = p_inbox_id AND alerted_at IS NULL
        RETURNING 1
    )
    SELECT EXISTS (SELECT 1 FROM marked)
$$;

-- True at most once in 24 hours: when Claude cannot be reached, the admin gets
-- one alert a day, not one per application. The journal row 'ai_alerted' is the
-- mark, and the caller sends the alert only on true: mark first, then send, as
-- with mark_inbox_alerted. The lock makes two runs at once agree on one alert.
CREATE OR REPLACE FUNCTION mark_ai_alerted(p_inbox_id bigint) RETURNS boolean
LANGUAGE plpgsql AS $$
BEGIN
    PERFORM pg_advisory_xact_lock(hashtext('partners-ai-alert'));
    IF EXISTS (SELECT 1 FROM automation_log
               WHERE action = 'ai_alerted' AND logged_at > now() - interval '24 hours') THEN
        RETURN false;
    END IF;
    INSERT INTO automation_log (workflow, entity_type, entity_id, action, result, error)
    VALUES ('partners-process', 'partner_inbox', p_inbox_id::text, 'ai_alerted', 'ok', NULL);
    RETURN true;
END
$$;

-- The managers heard about these partners (hot alert or morning digest).
-- Returns how many were marked now; already marked ones are left alone.
CREATE OR REPLACE FUNCTION mark_partner_notified(p_partner_ids bigint[]) RETURNS integer
LANGUAGE sql AS $$
    WITH marked AS (
        UPDATE partners SET notified_at = now()
        WHERE id = ANY (p_partner_ids) AND notified_at IS NULL
        RETURNING 1
    )
    SELECT count(*)::integer FROM marked
$$;

-- ===========================================================================
-- Scoring and routing by the team's sheets
-- ===========================================================================

-- A number from a sheet cell; '50 000' and '50,000' read as 50000. Anything
-- else raises an error that names the sheet row (p_where), so a typo in the
-- sheet shows up as an error instead of being skipped quietly.
CREATE OR REPLACE FUNCTION sheet_number(p_where text, p_value text) RETURNS numeric
LANGUAGE plpgsql IMMUTABLE AS $$
DECLARE
    v_clean text := regexp_replace(coalesce(p_value, ''), '[[:space:]\u00a0,]', '', 'g');
BEGIN
    IF v_clean !~ '^[+-]?\d+(\.\d+)?$' THEN
        RAISE EXCEPTION '%: "%" is not a number', p_where, p_value;
    END IF;
    RETURN v_clean::numeric;
END
$$;

-- Does a scoring rule match the partner's value? >=, < and between (A..B,
-- inclusive) compare numbers and work with audience_size only; = compares
-- numbers there and text elsewhere. in, not_in and contains take a comma
-- list, without case. A rule that cannot work raises an error naming it,
-- whatever the partner's value is.
CREATE OR REPLACE FUNCTION rule_matches(p_where text, p_field text, p_operator text,
                                        p_value text, p_actual text) RETURNS boolean
LANGUAGE plpgsql IMMUTABLE AS $$
DECLARE
    v_low  numeric;
    v_high numeric;
    v_list text[] := string_to_array(
        lower(regexp_replace(p_value, '[[:space:]]*,[[:space:]]*', ',', 'g')), ',');
BEGIN
    IF p_operator IN ('>=', '<', 'between') OR (p_operator = '=' AND p_field = 'audience_size') THEN
        IF p_field <> 'audience_size' THEN
            RAISE EXCEPTION '%: operator % works only with audience_size', p_where, p_operator;
        END IF;
        IF p_operator = 'between' THEN
            IF strpos(p_value, '..') = 0 THEN
                RAISE EXCEPTION '%: between needs a range like 10000..49999, not "%"',
                    p_where, p_value;
            END IF;
            v_low := sheet_number(p_where, split_part(p_value, '..', 1));
            v_high := sheet_number(p_where, split_part(p_value, '..', 2));
        ELSE
            v_low := sheet_number(p_where, p_value);
        END IF;
        RETURN CASE p_operator
            WHEN '>=' THEN p_actual::numeric >= v_low
            WHEN '<' THEN p_actual::numeric < v_low
            WHEN '=' THEN p_actual::numeric = v_low
            ELSE p_actual::numeric BETWEEN v_low AND v_high
        END;
    ELSIF p_operator NOT IN ('=', 'in', 'not_in', 'contains') THEN
        RAISE EXCEPTION '%: unknown operator "%"', p_where, p_operator;
    END IF;
    RETURN CASE p_operator
        WHEN '=' THEN lower(p_actual) = lower(p_value)
        WHEN 'in' THEN lower(p_actual) = ANY (v_list)
        WHEN 'not_in' THEN lower(p_actual) <> ALL (v_list)
        ELSE EXISTS (SELECT 1 FROM unnest(v_list) AS word
                     WHERE word <> '' AND strpos(lower(p_actual), word) > 0)
    END;
END
$$;

-- Score a partner by the rows of the "Scoring rules" sheet, as n8n reads them:
--   [{"Rule": "Big audience", "Field": "audience_size", "Operator": ">=",
--     "Value": "50000", "Points": "30"}, ...]
-- Rules are applied in sheet order. A rule is skipped when the partner's field
-- is empty; an unknown audience also sets the flag 'clarify' (a partner marked
-- 'manual_review' keeps that mark). Rows with Field 'category' are thresholds:
-- Rule is the category, Value the minimum score; the highest one reached wins,
-- else 'cold'. Rules without any threshold are an error: an empty tab comes as
-- [{}], and every partner would be cold without a word. Stores and returns
-- {score, breakdown, category, flag}.
CREATE OR REPLACE FUNCTION score_partner(p_partner_id bigint, p_rules jsonb) RETURNS jsonb
LANGUAGE plpgsql AS $$
DECLARE
    v_partner    partners;
    v_rule       jsonb;
    v_position   bigint;
    v_name       text;
    v_field      text;
    v_operator   text;
    v_value      text;
    v_where      text;
    v_actual     text;
    v_matched    boolean;
    v_points     integer;
    v_score      integer := 0;
    v_parts      text[] := '{}';
    v_categories text[] := '{}';
    v_minimums   numeric[] := '{}';
    v_category   text;
    v_breakdown  text;
    v_flag       text;
BEGIN
    SELECT * INTO v_partner FROM partners WHERE id = p_partner_id FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'partner % does not exist', p_partner_id;
    END IF;

    FOR v_rule, v_position IN
        SELECT r.value, r.ordinality FROM jsonb_array_elements(p_rules) WITH ORDINALITY AS r
    LOOP
        v_name := btrim(coalesce(v_rule->>'Rule', ''));
        v_field := lower(btrim(coalesce(v_rule->>'Field', '')));
        v_operator := lower(btrim(coalesce(v_rule->>'Operator', '')));
        v_value := btrim(coalesce(v_rule->>'Value', ''));
        CONTINUE WHEN v_name || v_field || v_operator || v_value = '';  -- an empty sheet row
        v_where := format('Scoring rule "%s"', coalesce(nullif(v_name, ''), 'row ' || v_position));

        IF v_field = 'category' THEN
            IF lower(v_name) NOT IN ('hot', 'warm', 'cold') THEN
                RAISE EXCEPTION '%: a category must be hot, warm or cold', v_where;
            ELSIF v_operator <> '>=' THEN
                RAISE EXCEPTION '%: a category threshold uses >=', v_where;
            END IF;
            v_categories := v_categories || lower(v_name);
            v_minimums := v_minimums || sheet_number(v_where, v_value);
            CONTINUE;
        ELSIF v_field NOT IN ('audience_size', 'audience_language', 'audience_country',
                              'platform', 'offer') THEN
            RAISE EXCEPTION '%: unknown field "%"', v_where, v_field;
        END IF;

        v_points := round(sheet_number(v_where, v_rule->>'Points'));
        v_actual := CASE v_field
            WHEN 'audience_size' THEN v_partner.audience_size::text
            WHEN 'audience_language' THEN v_partner.audience_language
            WHEN 'audience_country' THEN v_partner.audience_country
            WHEN 'platform' THEN v_partner.platform
            ELSE v_partner.offer
        END;
        -- Checked before the empty-field skip, so a broken rule fails on every partner.
        v_matched := rule_matches(v_where, v_field, v_operator, v_value, v_actual);
        IF v_actual IS NOT NULL AND v_matched THEN
            v_score := v_score + v_points;
            v_parts := v_parts || format('%s %s%s', v_name,
                                         CASE WHEN v_points >= 0 THEN '+' ELSE '' END, v_points);
        END IF;
    END LOOP;
    IF cardinality(v_categories) = 0 THEN
        RAISE EXCEPTION 'The "Scoring rules" tab has no category thresholds '
            '(rows with Field "category"): every partner would be cold';
    END IF;

    SELECT t.category INTO v_category
    FROM unnest(v_categories, v_minimums) AS t(category, minimum)
    WHERE v_score >= t.minimum
    ORDER BY t.minimum DESC
    LIMIT 1;
    v_category := coalesce(v_category, 'cold');
    v_breakdown := coalesce(nullif(array_to_string(v_parts, '; '), ''), 'no rules matched');
    v_flag := CASE
        WHEN v_partner.flag = 'manual_review' THEN 'manual_review'
        WHEN v_partner.audience_size IS NULL THEN 'clarify'
    END;

    UPDATE partners
    SET score = v_score, score_breakdown = v_breakdown, category = v_category,
        flag = v_flag, updated_at = now()
    WHERE id = p_partner_id;
    RETURN jsonb_build_object('score', v_score, 'breakdown', v_breakdown,
                              'category', v_category, 'flag', v_flag);
END
$$;

-- Partners in work (status new or in progress) per manager.
-- n8n writes these numbers into the "In work" column of the "Managers" sheet.
CREATE OR REPLACE FUNCTION manager_load() RETURNS TABLE (manager text, in_work integer)
LANGUAGE sql STABLE AS $$
    SELECT p.manager, (count(*) FILTER (WHERE p.status IN ('new', 'in_progress')))::integer
    FROM partners AS p
    WHERE p.manager IS NOT NULL
    GROUP BY p.manager
    ORDER BY p.manager
$$;

-- Pick a manager by the rows of the "Managers" sheet:
--   [{"Name": "Irina Volkova", "Role": "manager", "Languages": "ru", "Max": "30",
--     "On vacation": "no", "In work": "12"}, ...]
-- A partner who has a manager keeps them. Otherwise the candidates are the
-- managers who speak the partner's language (the audience language when it is
-- ru, ro or en, else the language of the message), are not on vacation and
-- have fewer partners in work than their Max (an empty Max has no limit). The
-- least loaded one wins; on equal load, the one whose first (main) language
-- is the partner's, then by name. Nobody fits: the first head of partnerships
-- in the sheet. Stores the manager and returns {manager, reason, load}; load
-- is the number of partners in work before this one.
CREATE OR REPLACE FUNCTION route_partner(p_partner_id bigint, p_managers jsonb) RETURNS jsonb
LANGUAGE plpgsql AS $$
DECLARE
    v_partner  partners;
    v_language text;
    v_pick     record;
BEGIN
    SELECT * INTO v_partner FROM partners WHERE id = p_partner_id FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'partner % does not exist', p_partner_id;
    END IF;
    IF v_partner.manager IS NOT NULL THEN
        RETURN jsonb_build_object(
            'manager', v_partner.manager, 'reason', 'already assigned',
            'load', coalesce((SELECT l.in_work FROM manager_load() AS l
                              WHERE l.manager = v_partner.manager), 0));
    END IF;
    v_language := CASE WHEN v_partner.audience_language IN ('ru', 'ro', 'en')
                       THEN v_partner.audience_language ELSE v_partner.message_language END;

    WITH team AS (
        SELECT btrim(m->>'Name') AS name,
               lower(btrim(coalesce(m->>'Role', ''))) AS role,
               string_to_array(lower(regexp_replace(coalesce(m->>'Languages', ''),
                                                    '[[:space:]]', '', 'g')), ',') AS languages,
               CASE WHEN btrim(coalesce(m->>'Max', '')) <> ''
                    THEN sheet_number(format('Manager "%s"', btrim(m->>'Name')), m->>'Max')
               END AS max_load,
               lower(btrim(coalesce(m->>'On vacation', ''))) IN ('yes', 'true', '1') AS on_vacation,
               t.position
        FROM jsonb_array_elements(p_managers) WITH ORDINALITY AS t(m, position)
        WHERE btrim(coalesce(m->>'Name', '')) <> ''
    ), ranked AS (
        SELECT team.name, team.role, team.position,
               coalesce(l.in_work, 0) AS load,
               coalesce(team.languages[1] = v_language, false) AS main_language,
               coalesce(team.role = 'manager' AND NOT team.on_vacation
                        AND v_language = ANY (team.languages)
                        AND (team.max_load IS NULL OR coalesce(l.in_work, 0) < team.max_load),
                        false) AS fits
        FROM team
        LEFT JOIN manager_load() AS l ON l.manager = team.name
    )
    SELECT ranked.name, ranked.load, ranked.fits INTO v_pick
    FROM ranked
    WHERE ranked.fits OR ranked.role = 'head'
    -- fitting managers first: the least loaded, then the one whose main language
    -- it is, then by name; heads after them, in sheet order
    ORDER BY ranked.fits DESC,
             CASE WHEN ranked.fits THEN ranked.load END,
             CASE WHEN ranked.fits THEN ranked.main_language END DESC,
             CASE WHEN ranked.fits THEN ranked.name END,
             ranked.position
    LIMIT 1;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'No manager available for % and no head in the Managers sheet',
            coalesce(v_language, 'an unknown language');
    END IF;

    UPDATE partners SET manager = v_pick.name, updated_at = now() WHERE id = p_partner_id;
    RETURN jsonb_build_object(
        'manager', v_pick.name,
        'reason', CASE WHEN v_pick.fits THEN format('speaks %s, lowest load', v_language)
                       ELSE format('no manager available for %s',
                                   coalesce(v_language, 'an unknown language')) END,
        'load', v_pick.load);
END
$$;

-- ===========================================================================
-- The CRM row
-- ===========================================================================

-- A cell value: the value itself, or an empty cell for NULL.
CREATE OR REPLACE FUNCTION sheet_cell(p_value anyelement) RETURNS json
LANGUAGE sql STABLE AS $$
    SELECT coalesce(to_json(p_value), to_json(''::text))
$$;

-- A moment in studio time: '2026-12-19 10:00'.
CREATE OR REPLACE FUNCTION studio_time(p_moment timestamptz) RETURNS text
LANGUAGE sql STABLE AS $$
    SELECT to_char(p_moment AT TIME ZONE 'Europe/Chisinau', 'YYYY-MM-DD HH24:MI')
$$;

-- One row of the "Applications" sheet, keyed by its headers in sheet order
-- (json, not jsonb: jsonb would reorder the keys). p_full = false leaves out
-- the columns people own (Manager, Status, First response, Partner code) and
-- the nightly ones (Players, Revenue): updating the row of a repeat
-- application must not undo what people wrote there.
CREATE OR REPLACE FUNCTION partner_sheet_row(p_partner_id bigint, p_full boolean) RETURNS json
LANGUAGE sql STABLE AS $$
    SELECT json_object_agg(cell.key, cell.value ORDER BY cell.position)
    FROM partners AS p,
         json_each(json_build_object(
             'Partner ID', p.id,
             'Nickname', p.nickname,
             'Platform', p.platform,
             'Channel', sheet_cell(p.channel_url),
             'Audience', sheet_cell(p.audience_size),
             'Audience language', sheet_cell(p.audience_language),
             'Country', sheet_cell(p.audience_country),
             'Offer', sheet_cell(p.offer),
             'Channels', array_to_string(p.channels, ', '),
             'Applications', p.applications_count,
             'Score', sheet_cell(p.score),
             'Score breakdown', sheet_cell(p.score_breakdown),
             'Category', sheet_cell(p.category),
             'Flag', sheet_cell(p.flag),
             'Manager', sheet_cell(p.manager),
             'Status', replace(p.status, '_', ' '),
             'First application', studio_time(p.first_application_at),
             'Last application', studio_time(p.last_application_at),
             'First response', sheet_cell(studio_time(p.first_response_at)),
             'Partner code', sheet_cell(p.partner_code),
             'Players', sheet_cell(p.players),
             'Revenue', sheet_cell(p.revenue),
             -- a cell holds 50,000 characters: keep the newest messages
             'Original text', CASE WHEN length(p.texts) > 45000
                                   THEN '…' || right(p.texts, 45000) ELSE p.texts END
         )) WITH ORDINALITY AS cell(key, value, position)
    WHERE p.id = p_partner_id
      AND (p_full OR cell.key NOT IN ('Manager', 'Status', 'First response', 'Partner code',
                                      'Players', 'Revenue'))
$$;

-- ===========================================================================
-- Control: statuses from the sheet, deadlines, digest, results
-- ===========================================================================

-- Bring the edits people made in the "Applications" sheet into the database:
--   [{"Partner ID": 12, "Status": "in progress", "Manager": "Irina Volkova",
--     "Partner code": "steam1"}, ...]
-- Writes only what changed: the status; the manager when a person put in
-- another one; the partner code, in upper case. A row is ignored whole when
-- its partner or status is unknown, or its code belongs to another partner.
-- When a status first leaves 'new', p_now (the time of the sync) becomes the
-- first response; a parameter, so the partner history can use past moments.
-- Returns {updated, ignored, first_responses: [{"Partner ID", "First response"}]}.
CREATE OR REPLACE FUNCTION sync_partner_statuses(p_rows jsonb, p_now timestamptz DEFAULT now())
RETURNS jsonb
LANGUAGE plpgsql AS $$
DECLARE
    v_row       jsonb;
    v_id        bigint;
    v_status    text;
    v_manager   text;
    v_code      text;
    v_partner   partners;
    v_responded boolean;
    v_updated   integer := 0;
    v_ignored   integer := 0;
    v_responses jsonb := '[]';
BEGIN
    FOR v_row IN SELECT value FROM jsonb_array_elements(p_rows) LOOP
        v_id := CASE WHEN btrim(v_row->>'Partner ID') ~ '^\d{1,18}$'
                     THEN btrim(v_row->>'Partner ID')::bigint END;
        -- 'In progress', 'in_progress' -> 'in_progress'
        v_status := regexp_replace(lower(btrim(coalesce(v_row->>'Status', ''))),
                                   '[[:space:]_]+', '_', 'g');
        v_status := CASE WHEN v_status IN ('new', 'in_progress', 'agreed', 'rejected')
                         THEN v_status END;
        v_manager := clean_text(v_row->>'Manager');
        v_code := upper(clean_text(v_row->>'Partner code'));

        SELECT * INTO v_partner FROM partners WHERE id = v_id FOR UPDATE;
        IF v_partner.id IS NULL OR v_status IS NULL
           OR EXISTS (SELECT 1 FROM partners WHERE partner_code = v_code AND id <> v_id) THEN
            v_ignored := v_ignored + 1;
            CONTINUE;
        END IF;
        CONTINUE WHEN v_status = v_partner.status
            AND (v_manager IS NULL OR v_manager = v_partner.manager)
            AND (v_code IS NULL OR v_code = v_partner.partner_code);

        v_responded := v_status <> 'new' AND v_partner.first_response_at IS NULL;
        UPDATE partners SET
            status = v_status,
            manager = coalesce(v_manager, manager),
            partner_code = coalesce(v_code, partner_code),
            first_response_at = CASE WHEN v_responded THEN p_now ELSE first_response_at END,
            updated_at = now()
        WHERE id = v_id;
        v_updated := v_updated + 1;
        IF v_responded THEN
            v_responses := v_responses || jsonb_build_object(
                'Partner ID', v_id, 'First response', studio_time(p_now));
        END IF;
    END LOOP;
    RETURN jsonb_build_object('updated', v_updated, 'ignored', v_ignored,
                              'first_responses', v_responses);
END
$$;

-- Applications nobody has taken into work in time (the status is still 'new'):
--   'reminder' to the manager, or to the head when there is no manager yet:
--       a hot one 4 hours after the application, announced at once; the rest
--       24 hours after the morning digest that told the manager about them
--       (notified_at), or after the application while no digest has;
--   'escalation' to the head: 24 hours after the reminder.
-- waiting_hours counts from the first application: how long the creator has
-- waited. Each is due once (see mark_partner_reminders). p_now lets tests move
-- the clock.
CREATE OR REPLACE FUNCTION partner_reminders_due(p_head text, p_now timestamptz DEFAULT now())
RETURNS TABLE (partner_id bigint, kind text, recipient text, manager text, nickname text,
               category text, waiting_hours integer)
LANGUAGE sql STABLE AS $$
    SELECT p.id, due.kind,
           CASE WHEN due.kind = 'reminder' THEN coalesce(p.manager, p_head) ELSE p_head END,
           p.manager, p.nickname, p.category,
           floor(extract(epoch FROM p_now - p.first_application_at) / 3600)::integer
    FROM partners AS p
    CROSS JOIN LATERAL (
        SELECT 'reminder' AS kind
        WHERE p.reminded_at IS NULL
          AND CASE WHEN p.category = 'hot'
                   THEN p.first_application_at + interval '4 hours'
                   ELSE coalesce(p.notified_at, p.first_application_at) + interval '24 hours'
              END <= p_now
        UNION ALL
        SELECT 'escalation'
        WHERE p.reminded_at <= p_now - interval '24 hours' AND p.escalated_at IS NULL
    ) AS due
    WHERE p.status = 'new'
    ORDER BY p.id
$$;

-- Remember that reminders or escalations went out; returns how many were marked.
CREATE OR REPLACE FUNCTION mark_partner_reminders(p_partner_ids bigint[], p_kind text,
                                                  p_now timestamptz DEFAULT now())
RETURNS integer
LANGUAGE plpgsql AS $$
DECLARE
    v_count integer;
BEGIN
    IF p_kind = 'reminder' THEN
        UPDATE partners SET reminded_at = p_now
        WHERE id = ANY (p_partner_ids) AND reminded_at IS NULL;
    ELSIF p_kind = 'escalation' THEN
        UPDATE partners SET escalated_at = p_now
        WHERE id = ANY (p_partner_ids) AND escalated_at IS NULL;
    ELSE
        RAISE EXCEPTION 'unknown kind "%": use reminder or escalation', p_kind;
    END IF;
    GET DIAGNOSTICS v_count = ROW_COUNT;
    RETURN v_count;
END
$$;

-- The morning digest: warm and cold applications that are still new and that
-- the managers have not heard about yet, per manager, best score first.
CREATE OR REPLACE FUNCTION partner_digest(p_now timestamptz DEFAULT now())
RETURNS TABLE (manager text, partner_id bigint, nickname text, platform text,
               audience_size integer, score integer, category text)
LANGUAGE sql STABLE AS $$
    SELECT p.manager, p.id, p.nickname, p.platform, p.audience_size, p.score, p.category
    FROM partners AS p
    WHERE p.status = 'new'
      AND p.notified_at IS NULL
      AND p.category IN ('warm', 'cold')
      AND p.first_application_at <= p_now
    ORDER BY p.manager, p.score DESC, p.id
$$;

-- Nightly results of the partners who have a code: the players who entered it
-- and what those players paid (successful payments, before the store
-- commission). Stores them on the partners and returns them.
CREATE OR REPLACE FUNCTION partner_results(p_now timestamptz DEFAULT now())
RETURNS TABLE (partner_id bigint, partner_code text, players integer, revenue numeric)
LANGUAGE sql AS $$
    WITH results AS (
        SELECT pa.id,
               count(DISTINCT pl.id)::integer AS players,
               coalesce(sum(pay.amount_gross) FILTER (WHERE pay.status = 'success'), 0) AS revenue
        FROM partners AS pa
        LEFT JOIN players AS pl ON upper(pl.partner_code) = pa.partner_code
        LEFT JOIN payments AS pay ON pay.player_id = pl.id
        WHERE pa.partner_code IS NOT NULL
        GROUP BY pa.id
    ), saved AS (
        UPDATE partners AS pa
        SET players = r.players, revenue = r.revenue, results_at = p_now
        FROM results AS r
        WHERE pa.id = r.id
        RETURNING pa.id, pa.partner_code, pa.players, pa.revenue
    )
    SELECT * FROM saved ORDER BY id
$$;
