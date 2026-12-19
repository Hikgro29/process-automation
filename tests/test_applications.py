"""Creator applications: profiles, texts in three languages, the intake payload."""

import csv
import dataclasses
import json
import random
import re
from collections import Counter
from datetime import datetime, timedelta, timezone

import pytest
from psycopg.types.json import Jsonb

from simulator.applications import (
    CHANNELS,
    MARKETS,
    PLATFORM_NAMES,
    TEMPLATES,
    audience_phrases,
    build_intake_payload,
    form_audiences,
    is_hot,
    make_creator,
    random_application,
    render_application,
)
from simulator.db import ROOT

T = datetime(2026, 12, 18, 9, 30, tzinfo=timezone.utc)
LANGUAGES = ("ru", "ro", "en")
SHEETS = ROOT / "sheets" / "partners"
ADDRESS = re.compile(r"[\w.+-]+@([\w-]+(?:\.[\w-]+)+)")

# The plan's two tabs, as n8n reads them from Google Sheets: every cell as text.
MANAGERS = [
    {"Name": "Irina Volkova", "Role": "manager", "Languages": "ru", "Max": "30", "On vacation": "no", "In work": ""},
    {"Name": "Andrei Popescu", "Role": "manager", "Languages": "ro, ru", "Max": "30", "On vacation": "no", "In work": ""},
    {"Name": "Emily Carter", "Role": "manager", "Languages": "en", "Max": "30", "On vacation": "no", "In work": ""},
    {"Name": "Victor Moraru", "Role": "head", "Languages": "ru, ro, en", "Max": "100", "On vacation": "no", "In work": ""},
]  # fmt: skip
SCORING_RULES = [
    {"Rule": "Big audience", "Field": "audience_size", "Operator": ">=", "Value": "50000", "Points": "30"},
    {"Rule": "Mid audience", "Field": "audience_size", "Operator": "between", "Value": "10000..49999", "Points": "15"},
    {"Rule": "Small audience", "Field": "audience_size", "Operator": "<", "Value": "1000", "Points": "-10"},
    {"Rule": "Game language", "Field": "audience_language", "Operator": "in", "Value": "ru, ro, en", "Points": "20"},
    {"Rule": "Outside markets", "Field": "audience_country", "Operator": "not_in", "Value": "MD, RO, KZ, UZ, GB, US, DE, PL", "Points": "-20"},
    {"Rule": "Video platform", "Field": "platform", "Operator": "in", "Value": "youtube, twitch", "Points": "10"},
    {"Rule": "hot", "Field": "category", "Operator": ">=", "Value": "60", "Points": ""},
    {"Rule": "warm", "Field": "category", "Operator": ">=", "Value": "30", "Points": ""},
]  # fmt: skip


def sheet_rows(name: str) -> list[dict]:
    with open(SHEETS / name, encoding="utf-8", newline="") as file:
        return list(csv.DictReader(file))


def applications(seed: int, count: int) -> list:
    rng = random.Random(seed)
    return [random_application(rng, T + timedelta(minutes=n), n) for n in range(count)]


def test_same_seed_gives_the_same_applications():
    assert applications(3, 40) == applications(3, 40)
    assert applications(3, 40) != applications(4, 40)


def test_sheet_templates_are_the_tabs_of_the_plan():
    assert sheet_rows("managers.csv") == MANAGERS
    assert sheet_rows("scoring_rules.csv") == SCORING_RULES


def test_payload_of_each_channel():
    rng = random.Random(5)
    creator = make_creator(rng, message_language="ro")
    form, discord, email = (
        render_application(rng, creator, channel, T, seq)
        for seq, channel in enumerate(CHANNELS)
    )
    for application in (form, discord, email):
        payload = application.to_payload()
        assert list(payload) == [
            "channel",
            "external_id",
            "raw_text",
            "form_fields",
            "received_at",
        ]
        assert payload["received_at"] == "2026-12-18T09:30:00+00:00"
        assert json.loads(json.dumps(payload)) == payload  # plain JSON for the webhook
    assert list(form.form_fields) == [
        "nickname",
        "platform",
        "channel_url",
        "audience_size",
        "audience_language",
        "country",
        "offer",
        "email",
    ]
    assert form.form_fields["channel_url"] == creator.channel_url
    assert discord.form_fields == {"discord_user": creator.discord_user}
    subject = email.form_fields["subject"]
    assert email.form_fields == {"from": creator.email, "subject": subject}
    assert email.raw_text.startswith(f"Subject: {subject}\n\n")
    assert form.external_id == "form-20261218093000-0"
    assert re.fullmatch(r"\d{19}", discord.external_id)  # like a Discord message id
    assert email.external_id == "<20261218093000.2@example.com>"


def test_payload_time_is_utc_and_optional():
    chisinau = timezone(timedelta(hours=2))
    received_at = datetime(2026, 12, 18, 11, 30, tzinfo=chisinau)
    payload = build_intake_payload("discord", "1", "Salut!", {}, received_at)
    assert payload["received_at"] == "2026-12-18T09:30:00+00:00"
    assert "received_at" not in build_intake_payload("form", "form-1", "Hi", {})
    with pytest.raises(ValueError, match="channel"):
        build_intake_payload("telegram", "1", "Hi", {})
    with pytest.raises(ValueError, match="time zone"):
        build_intake_payload(
            "email", "<1@example.com>", "Hi", {}, datetime(2026, 12, 18)
        )


def test_every_address_is_on_example_com():
    domains = Counter()
    for application in applications(8, 300):
        payload = json.dumps(application.to_payload(), ensure_ascii=False)
        domains.update(ADDRESS.findall(payload))
    assert set(domains) == {"example.com"}
    assert domains["example.com"] >= 300  # at least the form email or the Message-ID


def test_profiles_and_rates_look_plausible():
    rng = random.Random(2)
    creators = [make_creator(rng) for _ in range(1000)]
    assert {c.platform for c in creators} == {
        "youtube",
        "twitch",
        "tiktok",
        "instagram",
        "telegram",
    }
    sizes = sorted(c.audience_size for c in creators)
    assert 500 <= sizes[0] and sizes[-1] <= 1_200_000
    assert sizes[len(sizes) // 2] < 15_000  # most creators who apply are small
    same = sum(c.audience_language == c.message_language for c in creators)
    assert same / len(creators) > 0.75
    outside = sum(c.audience_country not in MARKETS for c in creators)
    assert 0.05 < outside / len(creators) < 0.25  # some live outside the markets
    assert 0.03 < sum(map(is_hot, creators)) / len(creators) < 0.15
    free_text = [a for a in applications(6, 600) if a.channel != "form"]
    no_audience = sum(not a.has_audience for a in free_text) / len(free_text)
    assert 0.08 < no_audience < 0.22


def test_every_template_renders_in_three_languages(conn):
    rng = random.Random(9)
    texts, languages = [], []
    for channel in CHANNELS:
        for number, template in enumerate(TEMPLATES[channel]):
            assert set(template) == set(LANGUAGES)
            for language in LANGUAGES:
                creator = make_creator(rng, message_language=language)
                for stated in (True, False):
                    text = render_application(
                        rng,
                        creator,
                        channel,
                        T,
                        len(texts),
                        include_link=stated,
                        include_audience=stated,
                        template=number,
                    ).raw_text
                    # Nothing is left of the template: no braces, brackets or gaps.
                    assert not re.search(r"[{}\[\]]|  | [,.]| \n|\n ", text), text
                    if channel != "form":
                        assert creator.nickname in text
                    texts.append(text)
                    languages.append(language)
    detected = conn.execute(
        "SELECT array_agg(detect_language(body) ORDER BY n) "
        "FROM unnest(%s::text[]) WITH ORDINALITY AS t(body, n)",
        (texts,),
    ).fetchone()[0]
    assert detected == languages


def test_is_hot_agrees_with_the_scoring_rules_of_the_sheet(conn):
    rules = Jsonb(sheet_rows("scoring_rules.csv"))
    rng = random.Random(4)
    asked = {True: Counter(), False: Counter()}
    nicknames = set()
    for seq in range(240):
        # every third creator is asked to be hot, every third not to be
        hot = (True, False, None)[seq % 3]
        creator = make_creator(rng, message_language=LANGUAGES[seq % 3], hot=hot)
        if creator.nickname in nicknames:
            continue  # another creator with this nickname would be a repeat
        nicknames.add(creator.nickname)
        application = render_application(rng, creator, "form", T, seq)
        inbox_id = conn.execute(
            "INSERT INTO partner_inbox (channel, external_id, raw_text, form_fields, "
            "received_at) VALUES (%s, %s, %s, %s, %s) RETURNING id",
            (
                application.channel,
                application.external_id,
                application.raw_text,
                Jsonb(application.form_fields),
                application.received_at,
            ),
        ).fetchone()[0]
        registered = conn.execute(
            "SELECT register_application(%s, fields_from_inbox(%s))",
            (inbox_id, inbox_id),
        ).fetchone()[0]
        assert registered["is_repeat"] is False
        category = conn.execute(
            "SELECT score_partner(%s, %s)->>'category'",
            (registered["partner_id"], rules),
        ).fetchone()[0]
        assert is_hot(creator) == (category == "hot"), creator
        if hot is not None:
            asked[hot][category] += 1
    assert set(asked[True]) == {"hot"}
    assert set(asked[False]) == {"warm", "cold"}
    assert sum(asked[True].values()) >= 60


def test_each_condition_of_is_hot_matters(conn, add_partner):
    rules = Jsonb(sheet_rows("scoring_rules.csv"))
    hot = make_creator(random.Random(1), hot=True)
    for change in (
        {},
        {"platform": "tiktok"},
        {"audience_size": 49_000},
        {"audience_language": "other"},
        {"audience_country": "RU"},
    ):
        variant = dataclasses.replace(hot, **change)
        partner_id = add_partner(
            platform=variant.platform,
            audience_size=variant.audience_size,
            audience_language=variant.audience_language,
            audience_country=variant.audience_country,
        )
        category = conn.execute(
            "SELECT score_partner(%s, %s)->>'category'", (partner_id, rules)
        ).fetchone()[0]
        assert is_hot(variant) == (category == "hot") == (change == {}), change


def test_rules_parser_finds_what_the_text_states(conn):
    rng = random.Random(21)
    rendered = []
    for seq in range(60):
        rendered.append(
            render_application(
                rng,
                make_creator(rng),
                ("discord", "email")[seq % 2],
                T,
                seq,
                include_link=seq % 3 != 0,
                include_audience=seq % 4 != 0,
            )
        )
    found = conn.execute(
        "SELECT normalize_channel_url(f->>'channel_url'), "
        "(f->>'audience_size')::integer, f->>'message_language', "
        "normalize_channel_url(t.url) "
        "FROM unnest(%s::text[], %s::text[]) WITH ORDINALITY AS t(body, url, n), "
        "extract_basic_fields(t.body) AS f ORDER BY t.n",
        (
            [a.raw_text for a in rendered],
            [a.creator.channel_url for a in rendered],
        ),
    ).fetchall()
    for application, (key, audience, language, true_key) in zip(rendered, found):
        stated = application.stated_fields()
        assert key == (true_key if stated["channel_url"] else None), (
            application.raw_text
        )
        assert audience == stated["audience_size"], application.raw_text
        assert language == application.creator.message_language
    assert (
        {a.has_link for a in rendered}
        == {a.has_audience for a in rendered}
        == {True, False}
    )


def test_rules_parser_reads_every_way_an_audience_is_written(conn):
    sizes, phrases = [], []
    for language in LANGUAGES:
        for platform in PLATFORM_NAMES:
            for size in (640, 4_700, 45_000, 185_000, 1_200_000):
                for phrase in audience_phrases(size, platform, language):
                    sizes.append(size)
                    phrases.append(phrase)
    found = conn.execute(
        "SELECT array_agg((extract_basic_fields(body)->>'audience_size')::integer "
        "ORDER BY n) FROM unnest(%s::text[]) WITH ORDINALITY AS t(body, n)",
        (phrases,),
    ).fetchone()[0]
    assert dict(zip(phrases, found)) == dict(zip(phrases, sizes))
    typed = [
        value for size in (640, 4_700, 1_200_000) for value in form_audiences(size)
    ]
    cleaned = conn.execute(
        "SELECT array_agg(clean_audience(value) ORDER BY n) "
        "FROM jsonb_array_elements(%s) WITH ORDINALITY AS t(value, n)",
        (Jsonb(typed),),
    ).fetchone()[0]
    assert cleaned == [640] * 5 + [4_700] * 6 + [1_200_000] * 6
